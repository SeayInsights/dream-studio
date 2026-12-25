"""WO-VERIFY-GRADES-DELIVERY task 1: record the boundary, do not search for it.

Verify has located a WO's work by grepping history for its uuid or title. That
fails for a squash merge, a reworded title, unpushed work, a commit naming the WO
by its human tag, or a non-git target — and none of those mean nothing was
delivered. Observed live on 758fbedd: "no commits found referencing 758fbedd",
for work that was merged and green on three platforms.

Recording ``start_commit`` at start makes the change set ``start_commit..HEAD``,
which needs no message convention and survives every case above.
"""

from __future__ import annotations

import json
import os
import subprocess
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from core.config.sqlite_bootstrap import bootstrap_database
from core.work_orders.delivery_boundary import (
    boundary_commit_range,
    read_delivery_boundary,
    record_delivery_boundary,
)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "state" / "studio.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    bootstrap_database(path)
    return path


def _git_repo(root: Path) -> tuple[Path, str]:
    """A real one-commit repo; returns (root, head_sha)."""
    root.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@e",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@e",
    }

    def git(*args: str) -> str:
        out = subprocess.run(
            ["git", *args],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=30,
        )
        assert out.returncode == 0, f"git {args}: {out.stderr}"
        return out.stdout.strip()

    git("init", "-q")
    (root / "a.txt").write_text("1", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "first")
    return root, git("rev-parse", "HEAD")


def _linked_checkout(repo: Path, checkout: Path) -> Path:
    result = subprocess.run(
        ["git", "worktree", "add", "-q", "-b", "checkout-test", str(checkout), "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return checkout


def test_checkout_binding_uses_the_worktree_for_boundaries_and_checks(db, tmp_path):
    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.delivery_boundary import record_delivery_boundary_end
    from core.work_orders.project_roots import checkout_binding_error, resolve_project_roots
    from core.work_orders.verify_executor import resolve_project_root

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    head = _second_commit(checkout)
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)

    corrected = bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=head,
        reason="The registered checkout is on an unrelated branch",
        db_path=db,
    )
    assert corrected["repo_root"] == str(checkout.resolve())
    assert corrected["start_commit"] == base
    assert corrected["end_commit"] == head
    assert resolve_project_root(wo_id, db) == checkout.resolve()
    assert resolve_project_roots(wo_id, db).roots == [checkout.resolve()]
    assert checkout_binding_error(wo_id, db) is None
    boundary = read_delivery_boundary(wo_id, db_path=db)
    assert boundary["checkout_binding_history"][0]["repo_root"] == str(repo)
    assert record_delivery_boundary_end(wo_id, repo_root=repo, db_path=db)["recorded"] is False
    assert record_delivery_boundary_end(wo_id, repo_root=checkout, db_path=db)["end_commit"] == head


def test_checkout_binding_rejects_another_repository_and_missing_worktree(db, tmp_path):
    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.project_roots import checkout_binding_error, resolve_project_roots

    repo, base = _git_repo(tmp_path / "repo")
    other, _ = _git_repo(tmp_path / "other")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    with pytest.raises(ValueError, match="not a checkout"):
        bind_delivery_checkout(
            wo_id,
            checkout=other,
            base_commit=base,
            end_commit=None,
            reason="This checkout is from another repository",
            db_path=db,
        )
    bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=None,
        reason="The registered checkout is the wrong worktree",
        db_path=db,
    )
    checkout.rename(tmp_path / "moved-worktree")
    assert "bound checkout unavailable" in checkout_binding_error(wo_id, db)
    assert resolve_project_roots(wo_id, db).primary is None
    from core.work_orders.close_main import check_close_gates, close_work_order

    with patch("core.work_orders.close_main._require_db", return_value=db):
        preview = check_close_gates(
            work_order_id=wo_id,
            source_root=repo,
        )
        closed = close_work_order(work_order_id=wo_id, source_root=repo, force=True)
    assert "bound checkout unavailable" in preview["error"]
    assert "bound checkout unavailable" in closed["error"]
    with (
        patch("core.work_orders.close_main._require_db", return_value=db),
        patch(
            "core.work_orders.project_roots.subprocess.run",
            side_effect=AssertionError("nonexecuting preview must not invoke Git"),
        ),
    ):
        no_exec = check_close_gates(work_order_id=wo_id, source_root=repo, run_checks=False)
    assert no_exec["gates_pass"] is False
    assert "checkout_binding" in no_exec["gates_not_run"]
    import sqlite3

    with sqlite3.connect(db) as conn:
        project_id = conn.execute(
            "SELECT project_id FROM business_work_orders WHERE work_order_id = ?", (wo_id,)
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO business_tasks"
            " (task_id, work_order_id, project_id, title, status, created_at, updated_at)"
            " VALUES (?, ?, ?, 'Check checkout binding', 'complete', ?, ?)",
            (
                str(uuid.uuid4()),
                wo_id,
                project_id,
                "2026-12-22T00:00:00+00:00",
                "2026-12-22T00:00:00+00:00",
            ),
        )
    from core.work_orders.verify_main import verify_work_order

    with (
        patch("core.work_orders.verify_main._require_db", return_value=db),
        patch(
            "core.work_orders.verify_graders._run_graders_parallel",
            side_effect=AssertionError("provider must not be contacted"),
        ),
    ):
        verdict = verify_work_order(work_order_id=wo_id, source_root=repo)
    assert "bound checkout unavailable" in verdict["error"]


def test_start_from_a_linked_checkout_records_that_checkout(db, tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    from interfaces.cli.commands.work_order_lifecycle import _work_order_start

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    head = _second_commit(checkout)
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    import sqlite3

    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE business_work_orders SET status = 'created' WHERE work_order_id = ?",
            (wo_id,),
        )
    fake_paths = MagicMock()
    fake_paths.sqlite_path = db
    fake_paths.dream_studio_home = tmp_path
    monkeypatch.chdir(checkout)
    with (
        patch("interfaces.cli.ds.resolve_installed_runtime_paths", return_value=fake_paths),
        patch("core.installed_runtime.resolve_installed_runtime_paths", return_value=fake_paths),
    ):
        result = _work_order_start(
            work_order_id=wo_id,
            source_root=repo,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
            accept_no_brief=True,
        )
        monkeypatch.chdir(repo)
        resumed = _work_order_start(
            work_order_id=wo_id,
            source_root=repo,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
            accept_no_brief=True,
        )
    assert result == 0
    assert resumed == 0
    boundary = read_delivery_boundary(wo_id, db_path=db)
    assert boundary["repo_root"] == str(checkout.resolve())
    assert boundary["start_commit"] == head
    assert boundary["start_commit"] != base
    assert boundary["checkout_bound"] is True


def test_start_from_registered_checkout_does_not_bind_branch_head(db, tmp_path, monkeypatch):
    import sqlite3
    from unittest.mock import MagicMock

    from interfaces.cli.commands.work_order_lifecycle import _work_order_start

    repo, _ = _git_repo(tmp_path / "repo")
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE business_work_orders SET status = 'created' WHERE work_order_id = ?", (wo_id,)
        )
    fake_paths = MagicMock(sqlite_path=db, dream_studio_home=tmp_path)
    monkeypatch.chdir(repo)
    with patch("core.installed_runtime.resolve_installed_runtime_paths", return_value=fake_paths):
        result = _work_order_start(
            work_order_id=wo_id,
            source_root=repo,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
            accept_no_brief=True,
        )
    assert result == 0
    assert read_delivery_boundary(wo_id, db_path=db)["checkout_bound"] is False
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE business_work_orders SET status = 'created' WHERE work_order_id = ?", (wo_id,)
        )
    with patch("core.installed_runtime.resolve_installed_runtime_paths", return_value=fake_paths):
        restarted = _work_order_start(
            work_order_id=wo_id,
            source_root=repo,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
            accept_no_brief=True,
        )
    assert restarted == 0


def test_bound_work_order_survives_a_lost_boundary_by_refusing_review(db, tmp_path):
    from core.work_orders.artifacts import set_wo_artifact
    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.project_roots import checkout_binding_error

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=None,
        reason="The work was started from the linked checkout",
        db_path=db,
    )
    assert set_wo_artifact(
        wo_id,
        "report",
        "{broken json",
        instance_key="delivery_boundary",
        db_path=db,
    )
    assert "binding evidence is missing" in checkout_binding_error(wo_id, db)


def test_bound_checkout_rejects_unrelated_head_and_empty_repaired_range(db, tmp_path):
    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.project_roots import checkout_binding_error

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    head = _second_commit(checkout)
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    with pytest.raises(ValueError, match="empty commit range"):
        bind_delivery_checkout(
            wo_id,
            checkout=checkout,
            base_commit=head,
            end_commit=head,
            reason="A correction must include the delivered commits",
            db_path=db,
        )
    bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=head,
        reason="The work was committed in the linked checkout",
        db_path=db,
    )
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@e",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@e",
    }
    for args in (("checkout", "--orphan", "unrelated"), ("commit", "--allow-empty", "-qm", "root")):
        result = subprocess.run(
            ["git", *args],
            cwd=checkout,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
    assert "does not descend" in checkout_binding_error(wo_id, db)


def test_bound_start_write_failure_keeps_work_order_created(db, tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    from interfaces.cli.commands.work_order_lifecycle import _work_order_start

    repo, _ = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    import sqlite3

    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE business_work_orders SET status = 'created' WHERE work_order_id = ?", (wo_id,)
        )
    fake_paths = MagicMock(sqlite_path=db, dream_studio_home=tmp_path)
    monkeypatch.chdir(checkout)
    with (
        patch("interfaces.cli.ds.resolve_installed_runtime_paths", return_value=fake_paths),
        patch("core.installed_runtime.resolve_installed_runtime_paths", return_value=fake_paths),
        patch(
            "core.work_orders.delivery_boundary._write_bound_boundary",
            side_effect=OSError("write failed"),
        ),
    ):
        result = _work_order_start(
            work_order_id=wo_id,
            source_root=repo,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
            accept_no_brief=True,
        )
    assert result == 1
    with sqlite3.connect(db) as conn:
        status = conn.execute(
            "SELECT status FROM business_work_orders WHERE work_order_id = ?", (wo_id,)
        ).fetchone()[0]
    assert status == "created"
    assert read_delivery_boundary(wo_id, db_path=db) is None


def test_bound_work_order_with_both_artifacts_lost_refuses_review(db, tmp_path):
    import sqlite3

    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.project_roots import checkout_binding_error

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=None,
        reason="Recovering a work order started in the wrong checkout",
        db_path=db,
    )
    with sqlite3.connect(db) as conn:
        assert (
            conn.execute(
                "SELECT checkout_bound FROM business_work_orders WHERE work_order_id = ?", (wo_id,)
            ).fetchone()[0]
            == 1
        )
        conn.execute(
            "DELETE FROM business_work_order_artifacts WHERE work_order_id = ?"
            " AND kind = 'report' AND instance_key IN ('delivery_boundary', 'checkout_binding_marker')",
            (wo_id,),
        )
    assert "binding evidence is missing" in checkout_binding_error(wo_id, db)
    from core.work_orders.close_main import close_work_order

    with patch("core.work_orders.close_main._require_db", return_value=db):
        result = close_work_order(work_order_id=wo_id, source_root=repo, force=True)
    assert result["ok"] is False
    assert "binding evidence is missing" in result["error"]


def test_migration_backfills_existing_checkout_bindings(tmp_path):
    import sqlite3

    from core.work_orders.checkout_binding import bind_delivery_checkout

    legacy_db = tmp_path / "legacy.db"
    bootstrap_database(legacy_db, target_version=161)
    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    wo_id = _wo_with_boundary(legacy_db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=legacy_db)
    bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=None,
        reason="The work was already bound before migration 162",
        db_path=legacy_db,
    )
    assert bootstrap_database(legacy_db) == 162
    with sqlite3.connect(legacy_db) as conn:
        assert (
            conn.execute(
                "SELECT checkout_bound FROM business_work_orders WHERE work_order_id = ?", (wo_id,)
            ).fetchone()[0]
            == 1
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM business_work_order_checkout_guards"
                " WHERE work_order_id = ?",
                (wo_id,),
            ).fetchone()[0]
            == 1
        )
        project_id = conn.execute(
            "SELECT project_id FROM business_work_orders WHERE work_order_id = ?", (wo_id,)
        ).fetchone()[0]
        conn.execute(
            "DELETE FROM business_work_order_artifacts WHERE work_order_id = ?"
            " AND kind = 'report' AND instance_key = 'checkout_binding_marker'",
            (wo_id,),
        )
        conn.execute("DELETE FROM business_work_orders WHERE work_order_id = ?", (wo_id,))
        conn.execute(
            "INSERT INTO business_work_orders (work_order_id, project_id, status)"
            " VALUES (?, ?, 'in_progress')",
            (wo_id, project_id),
        )
        assert (
            conn.execute(
                "SELECT checkout_bound FROM business_work_orders WHERE work_order_id = ?", (wo_id,)
            ).fetchone()[0]
            == 1
        )


def test_migration_162_replay_preserves_both_binding_artifacts(tmp_path):
    import sqlite3

    database = tmp_path / "replay.db"
    assert bootstrap_database(database) == 162
    conn = sqlite3.connect(database)
    try:
        conn.execute(
            "INSERT INTO business_work_orders (work_order_id, status) VALUES (?, ?)",
            ("bound-work-order", "created"),
        )
        conn.executemany(
            "INSERT INTO business_work_order_artifacts"
            " (work_order_id, kind, instance_key, content) VALUES (?, ?, ?, ?)",
            [
                ("bound-work-order", "report", "checkout_binding_marker", "{}"),
                ("bound-work-order", "report", "delivery_boundary", "{}"),
            ],
        )
        conn.execute(
            "UPDATE business_work_orders SET checkout_bound = 1 WHERE work_order_id = ?",
            ("bound-work-order",),
        )
        conn.execute("DELETE FROM _schema_version WHERE version = 162")
        conn.commit()
    finally:
        conn.close()

    assert bootstrap_database(database) == 162
    conn = sqlite3.connect(database)
    try:
        keys = {
            row[0]
            for row in conn.execute(
                "SELECT instance_key FROM business_work_order_artifacts WHERE work_order_id = ?",
                ("bound-work-order",),
            )
        }
        flag = conn.execute(
            "SELECT checkout_bound FROM business_work_orders WHERE work_order_id = ?",
            ("bound-work-order",),
        ).fetchone()[0]
        guard = conn.execute(
            "SELECT COUNT(*) FROM business_work_order_checkout_guards WHERE work_order_id = ?",
            ("bound-work-order",),
        ).fetchone()[0]
    finally:
        conn.close()
    assert keys == {"checkout_binding_marker", "delivery_boundary"}
    assert (flag, guard) == (1, 1)


def test_new_binding_guard_survives_replace_without_delete_trigger(db, tmp_path):
    import sqlite3

    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.project_roots import checkout_binding_error

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=None,
        reason="Use the linked checkout for this work order",
        db_path=db,
    )
    with sqlite3.connect(db) as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM business_work_order_checkout_guards WHERE work_order_id = ?",
                (wo_id,),
            ).fetchone()[0]
            == 1
        )
        project_id = conn.execute(
            "SELECT project_id FROM business_work_orders WHERE work_order_id = ?", (wo_id,)
        ).fetchone()[0]
        conn.execute(
            "INSERT OR REPLACE INTO business_work_orders (work_order_id, project_id, status)"
            " VALUES (?, ?, 'in_progress')",
            (wo_id, project_id),
        )
        assert (
            conn.execute(
                "SELECT checkout_bound FROM business_work_orders WHERE work_order_id = ?", (wo_id,)
            ).fetchone()[0]
            == 1
        )
        conn.execute(
            "DELETE FROM business_work_order_artifacts WHERE work_order_id = ?"
            " AND kind = 'report' AND instance_key IN ('delivery_boundary', 'checkout_binding_marker')",
            (wo_id,),
        )
    assert "binding evidence is missing" in checkout_binding_error(wo_id, db)


def test_bound_write_refuses_absent_work_order_row_atomically(db, tmp_path):
    from core.work_orders.artifacts import get_wo_artifact
    from core.work_orders.delivery_boundary import _boundary_transaction, _write_bound_boundary

    repo, base = _git_repo(tmp_path / "repo")
    wo_id = str(uuid.uuid4())
    boundary = {
        "work_order_id": wo_id,
        "repo_root": str(repo),
        "start_commit": base,
        "checkout_bound": True,
    }
    with pytest.raises(RuntimeError, match="work order row is missing"):
        with _boundary_transaction(db) as conn:
            _write_bound_boundary(
                wo_id,
                boundary,
                conn=conn,
                db_path=db,
                generator="test bound write",
                project_root=repo,
            )
    assert get_wo_artifact(wo_id, "report", instance_key="delivery_boundary", db_path=db) is None
    assert (
        get_wo_artifact(wo_id, "report", instance_key="checkout_binding_marker", db_path=db) is None
    )


def test_bound_work_order_with_registered_path_missing_refuses_review(db, tmp_path):
    import sqlite3

    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.close_main import close_work_order
    from core.work_orders.project_roots import checkout_binding_error
    from core.work_orders.verify_main import verify_work_order

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=None,
        reason="Work was performed in the linked checkout",
        db_path=db,
    )
    _add_complete_task(db, wo_id)
    repo.rename(tmp_path / "moved-repo")
    assert "bound checkout unavailable" in checkout_binding_error(wo_id, db)
    with (
        patch("core.work_orders.close_main._require_db", return_value=db),
        patch("core.work_orders.verify_main._require_db", return_value=db),
    ):
        closed = close_work_order(work_order_id=wo_id, source_root=tmp_path, force=True)
        verified = verify_work_order(work_order_id=wo_id, source_root=tmp_path)
    assert closed["ok"] is False
    assert verified["ok"] is False
    assert "bound checkout unavailable" in closed["error"]
    assert "bound checkout unavailable" in verified["error"]
    with sqlite3.connect(db) as conn:
        project_id = conn.execute(
            "SELECT project_id FROM business_work_orders WHERE work_order_id = ?", (wo_id,)
        ).fetchone()[0]
        conn.execute(
            "UPDATE business_projects SET project_path = NULL WHERE project_id = ?", (project_id,)
        )
    assert "bound checkout unavailable" in checkout_binding_error(wo_id, db)
    with (
        patch("core.work_orders.close_main._require_db", return_value=db),
        patch("core.work_orders.verify_main._require_db", return_value=db),
    ):
        assert (
            close_work_order(work_order_id=wo_id, source_root=tmp_path, force=True)["ok"] is False
        )
        assert verify_work_order(work_order_id=wo_id, source_root=tmp_path)["ok"] is False
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM business_projects WHERE project_id = ?", (project_id,))
    assert "bound checkout unavailable" in checkout_binding_error(wo_id, db)
    with (
        patch("core.work_orders.close_main._require_db", return_value=db),
        patch("core.work_orders.verify_main._require_db", return_value=db),
    ):
        assert (
            close_work_order(work_order_id=wo_id, source_root=tmp_path, force=True)["ok"] is False
        )
        assert verify_work_order(work_order_id=wo_id, source_root=tmp_path)["ok"] is False


def test_verify_refuses_authority_query_failure(db, tmp_path):
    from core.work_orders.artifacts import has_wo_artifact
    from core.work_orders.project_roots import ProjectRoots
    from core.work_orders.verify_main import verify_work_order

    repo, _ = _git_repo(tmp_path / "repo")
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    _add_complete_task(db, wo_id)
    with (
        patch("core.work_orders.verify_main._require_db", return_value=db),
        patch(
            "core.work_orders.project_roots.resolve_project_roots",
            return_value=ProjectRoots(reason="authority query failed: database is locked"),
        ),
        patch("core.work_orders.verify_graders._run_graders_parallel", side_effect=AssertionError),
    ):
        result = verify_work_order(work_order_id=wo_id, source_root=repo)
    assert result["ok"] is False
    assert "authority query failed" in result["error"]
    assert not has_wo_artifact(wo_id, "review_verdict", db_path=db)


def test_bound_checkout_can_be_repaired_after_worktree_removal(db, tmp_path):
    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.project_roots import checkout_binding_error

    repo, base = _git_repo(tmp_path / "repo")
    original = _linked_checkout(repo, tmp_path / "original")
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    bind_delivery_checkout(
        wo_id,
        checkout=original,
        base_commit=base,
        end_commit=None,
        reason="The work began in this linked checkout",
        db_path=db,
    )
    removed = subprocess.run(
        ["git", "worktree", "remove", "--force", str(original)], cwd=repo, capture_output=True
    )
    assert removed.returncode == 0
    replacement = tmp_path / "replacement"
    added = subprocess.run(
        ["git", "worktree", "add", "-q", "-b", "replacement-test", str(replacement), "HEAD"],
        cwd=repo,
        capture_output=True,
    )
    assert added.returncode == 0
    assert "bound checkout unavailable" in checkout_binding_error(wo_id, db)
    bind_delivery_checkout(
        wo_id,
        checkout=replacement,
        base_commit=base,
        end_commit=None,
        reason="The original worktree was removed; this replaces it",
        db_path=db,
    )
    assert checkout_binding_error(wo_id, db) is None
    boundary = read_delivery_boundary(wo_id, db_path=db)
    assert boundary["repo_root"] == str(replacement.resolve())
    assert boundary["checkout_binding_history"][-1]["repo_root"] == str(original.resolve())


def _add_complete_task(db: Path, wo_id: str) -> None:
    import sqlite3

    with sqlite3.connect(db) as conn:
        project_id = conn.execute(
            "SELECT project_id FROM business_work_orders WHERE work_order_id = ?", (wo_id,)
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO business_tasks"
            " (task_id, work_order_id, project_id, title, status, created_at, updated_at)"
            " VALUES (?, ?, ?, 'Review checkout binding', 'complete', ?, ?)",
            (
                str(uuid.uuid4()),
                wo_id,
                project_id,
                "2026-12-22T00:00:00+00:00",
                "2026-12-22T00:00:00+00:00",
            ),
        )


def test_checkout_inspection_timeout_does_not_start_unbound(db, tmp_path, monkeypatch):
    import sqlite3
    from unittest.mock import MagicMock

    from interfaces.cli.commands.work_order_lifecycle import _work_order_start

    repo, _ = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE business_work_orders SET status = 'created' WHERE work_order_id = ?", (wo_id,)
        )
    fake_paths = MagicMock(sqlite_path=db, dream_studio_home=tmp_path)
    monkeypatch.chdir(checkout)
    with (
        patch("core.installed_runtime.resolve_installed_runtime_paths", return_value=fake_paths),
        patch(
            "core.work_orders.project_roots.subprocess.run",
            side_effect=subprocess.TimeoutExpired("git rev-parse", 10),
        ),
    ):
        result = _work_order_start(
            work_order_id=wo_id,
            source_root=repo,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
            accept_no_brief=True,
        )
    assert result == 1
    assert read_delivery_boundary(wo_id, db_path=db) is None
    with sqlite3.connect(db) as conn:
        assert (
            conn.execute(
                "SELECT status FROM business_work_orders WHERE work_order_id = ?", (wo_id,)
            ).fetchone()[0]
            == "created"
        )


def test_late_start_cannot_overwrite_a_checkout_correction(db, tmp_path):
    from core.work_orders.checkout_binding import bind_delivery_checkout

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=None,
        reason="The start happened in the registered checkout by mistake",
        db_path=db,
    )
    late = record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    assert late["recorded"] is False
    boundary = read_delivery_boundary(wo_id, db_path=db)
    assert boundary["repo_root"] == str(checkout.resolve())
    assert len(boundary["checkout_binding_history"]) == 1


def test_bound_checkout_rejects_head_that_lost_pinned_end(db, tmp_path):
    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.project_roots import checkout_binding_error

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    head = _second_commit(checkout)
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=head,
        reason="The work was completed in this linked checkout",
        db_path=db,
    )
    result = subprocess.run(["git", "reset", "--hard", base], cwd=checkout, capture_output=True)
    assert result.returncode == 0
    _second_commit(checkout, content="a different branch of work")
    assert "does not contain its recorded end commit" in checkout_binding_error(wo_id, db)


def test_close_bound_work_order_refuses_failed_end_stamp(db, tmp_path):
    import sqlite3

    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.close_main import close_work_order

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=None,
        reason="The delivered work belongs to this linked checkout",
        db_path=db,
    )
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE business_work_orders SET status = 'pushed' WHERE work_order_id = ?", (wo_id,)
        )
    with (
        patch("core.work_orders.close_main._require_db", return_value=db),
        patch(
            "core.work_orders.delivery_boundary._write_bound_boundary",
            side_effect=OSError("disk full"),
        ),
    ):
        result = close_work_order(work_order_id=wo_id, source_root=repo, force=True)
    assert result["ok"] is False
    assert "end commit could not be recorded" in result["error"]
    with sqlite3.connect(db) as conn:
        assert (
            conn.execute(
                "SELECT status FROM business_work_orders WHERE work_order_id = ?", (wo_id,)
            ).fetchone()[0]
            == "pushed"
        )


def test_close_refuses_ci_repair_that_changes_the_reviewed_range(db, tmp_path):
    import sqlite3

    from core.work_orders.artifacts import set_wo_artifact
    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.close_main import close_work_order

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    reviewed_end = _second_commit(checkout)
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=reviewed_end,
        reason="The reviewed change belongs to this checkout",
        db_path=db,
    )
    assert set_wo_artifact(
        wo_id,
        "review_verdict",
        '{"passed": true}',
        db_path=db,
        generator="ds work-order verify",
        project_root=checkout,
    )
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE business_work_orders SET status = 'ci_issues' WHERE work_order_id = ?",
            (wo_id,),
        )

    def repair_during_close(*_args, **_kwargs):
        repaired_end = _second_commit(checkout, content="CI repair during close")
        bind_delivery_checkout(
            wo_id,
            checkout=checkout,
            base_commit=base,
            end_commit=repaired_end,
            reason="CI repair arrived after close evaluated the old review",
            db_path=db,
        )
        return None

    with (
        patch("core.work_orders.close_main._require_db", return_value=db),
        patch("core.work_orders.close_main.main_ci_blocks_close", side_effect=repair_during_close),
    ):
        result = close_work_order(work_order_id=wo_id, source_root=repo, force=True)
    assert result["ok"] is False
    assert "changed while close evaluated" in result["error"]
    with sqlite3.connect(db) as conn:
        assert (
            conn.execute(
                "SELECT status FROM business_work_orders WHERE work_order_id = ?", (wo_id,)
            ).fetchone()[0]
            == "ci_issues"
        )


def test_bound_end_stamp_refuses_to_replace_a_reviewed_commit(db, tmp_path):
    import sqlite3

    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.close_main import close_work_order
    from core.work_orders.delivery_boundary import (
        read_delivery_boundary,
        record_delivery_boundary_end,
    )

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    reviewed = _second_commit(checkout, content="reviewed work")
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=reviewed,
        reason="The reviewed change is pinned to this linked checkout",
        db_path=db,
    )

    later = _second_commit(checkout, content="later unrelated work")
    assert later != reviewed
    result = record_delivery_boundary_end(wo_id, repo_root=checkout, db_path=db)

    assert result["recorded"] is False
    assert "differs from its recorded end commit" in result["reason"]
    assert read_delivery_boundary(wo_id, db_path=db)["end_commit"] == reviewed

    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE business_work_orders SET status = 'pushed' WHERE work_order_id = ?", (wo_id,)
        )
    with patch("core.work_orders.close_main._require_db", return_value=db):
        closed = close_work_order(work_order_id=wo_id, source_root=repo, force=True)
    assert closed["ok"] is False
    assert "end commit could not be recorded" in closed["error"]
    assert read_delivery_boundary(wo_id, db_path=db)["end_commit"] == reviewed


def test_checkout_correction_and_end_stamp_serialize(db, tmp_path, monkeypatch):
    import threading
    import time

    from core.work_orders import checkout_binding
    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.delivery_boundary import (
        read_checkout_marker,
        record_delivery_boundary_end,
    )

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    head = _second_commit(checkout)
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    entered = threading.Event()
    release = threading.Event()
    original = checkout_binding._write_bound_boundary

    def hold_write(*args, **kwargs):
        entered.set()
        assert release.wait(2)
        return original(*args, **kwargs)

    monkeypatch.setattr(checkout_binding, "_write_bound_boundary", hold_write)
    results = {}

    def bind():
        results["bind"] = bind_delivery_checkout(
            wo_id,
            checkout=checkout,
            base_commit=base,
            end_commit=head,
            reason="Correct the registered checkout before end stamping",
            db_path=db,
        )

    def stamp():
        results["stamp"] = record_delivery_boundary_end(wo_id, repo_root=repo, db_path=db)

    binder = threading.Thread(target=bind)
    ender = threading.Thread(target=stamp)
    binder.start()
    assert entered.wait(2)
    ender.start()
    time.sleep(0.05)
    release.set()
    binder.join(3)
    ender.join(3)
    assert not binder.is_alive() and not ender.is_alive()
    assert results["bind"]["repo_root"] == str(checkout.resolve())
    assert results["stamp"]["recorded"] is False
    boundary = read_delivery_boundary(wo_id, db_path=db)
    assert boundary["repo_root"] == str(checkout.resolve())
    assert read_checkout_marker(wo_id, db_path=db)["repo_root"] == str(checkout.resolve())


def test_marker_repair_preserves_an_existing_review_verdict(db, tmp_path):
    import sqlite3

    from core.work_orders.artifacts import get_wo_artifact, set_wo_artifact
    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.delivery_boundary import read_checkout_marker

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(
        wo_id,
        repo_root=checkout,
        db_path=db,
        checkout_bound=True,
    )
    assert set_wo_artifact(wo_id, "review_verdict", '{"passed": false}', db_path=db)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "DELETE FROM business_work_order_artifacts"
            " WHERE work_order_id = ? AND kind = 'report' AND instance_key = 'checkout_binding_marker'",
            (wo_id,),
        )
    assert read_checkout_marker(wo_id, db_path=db) is None
    result = bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=None,
        reason="Backfill the marker for a bound work order",
        db_path=db,
    )
    assert result["marker_repaired"] is True
    assert read_checkout_marker(wo_id, db_path=db)["repo_root"] == str(checkout.resolve())
    assert json.loads(get_wo_artifact(wo_id, "review_verdict", db_path=db))["passed"] is False


def test_empty_bound_root_cannot_be_repaired_or_end_stamped(db, tmp_path, monkeypatch):
    import sqlite3

    from core.work_orders.artifacts import set_wo_artifact
    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.delivery_boundary import record_delivery_boundary_end

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=checkout, db_path=db, checkout_bound=True)
    boundary = read_delivery_boundary(wo_id, db_path=db)
    boundary["repo_root"] = ""
    assert set_wo_artifact(
        wo_id, "report", json.dumps(boundary), instance_key="delivery_boundary", db_path=db
    )
    with sqlite3.connect(db) as conn:
        conn.execute(
            "DELETE FROM business_work_order_artifacts"
            " WHERE work_order_id = ? AND kind = 'report' AND instance_key = 'checkout_binding_marker'",
            (wo_id,),
        )

    monkeypatch.chdir(checkout)
    with pytest.raises(ValueError, match="recorded checkout"):
        bind_delivery_checkout(
            wo_id,
            checkout=checkout,
            base_commit=base,
            end_commit=None,
            reason="Repair the marker after a missing checkout root",
            db_path=db,
        )
    stamped = record_delivery_boundary_end(wo_id, repo_root=checkout, db_path=db)
    assert stamped["recorded"] is False
    assert "bound checkout unavailable" in stamped["reason"]
    assert read_delivery_boundary(wo_id, db_path=db)["repo_root"] == ""


def test_git_enumeration_error_refuses_ownership_and_attribution(db, tmp_path, monkeypatch):
    from core.work_orders.artifacts import set_wo_artifact
    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.range_attribution import (
        CommitOwnershipNotRecorded,
        attribute_range,
        read_owned_commits,
        record_commit_ownership,
    )

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    head = _second_commit(checkout)
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    assert set_wo_artifact(wo_id, "review_verdict", '{"passed": false}', db_path=db)
    assert set_wo_artifact(
        wo_id,
        "report",
        json.dumps({"commits": [base]}),
        instance_key="owned_commits",
        db_path=db,
    )
    real_run = subprocess.run

    def fail_log(cmd, *args, **kwargs):
        if cmd[:2] == ["git", "log"]:
            raise OSError("Git reader unavailable")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr("core.work_orders.range_attribution.subprocess.run", fail_log)
    with pytest.raises(CommitOwnershipNotRecorded, match="enumeration could not run"):
        record_commit_ownership(wo_id, repo_root=checkout, db_path=db, since=base)
    with pytest.raises(CommitOwnershipNotRecorded, match="enumeration could not run"):
        attribute_range(wo_id, f"{base}..HEAD", repo_root=checkout, db_path=db)
    with pytest.raises(CommitOwnershipNotRecorded, match="enumeration could not run"):
        bind_delivery_checkout(
            wo_id,
            checkout=checkout,
            base_commit=base,
            end_commit=head,
            reason="Replace the checkout after a failed review",
            db_path=db,
        )
    assert read_owned_commits(wo_id, db_path=db) == [base]
    assert read_delivery_boundary(wo_id, db_path=db)["repo_root"] == str(repo.resolve())


def test_failed_review_can_be_rebound_with_the_failure_preserved(db, tmp_path):
    from core.work_orders.artifacts import get_wo_artifact, set_wo_artifact
    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.delivery_boundary import read_delivery_boundary
    from core.work_orders.range_attribution import read_owned_commits

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    head = _second_commit(checkout)
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    failed = '{"passed": false, "reason": "old checkout"}'
    assert set_wo_artifact(wo_id, "review_verdict", failed, db_path=db)
    old_owned = json.dumps({"commits": [base]})
    assert set_wo_artifact(wo_id, "report", old_owned, instance_key="owned_commits", db_path=db)

    bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=head,
        reason="The failed review covered the wrong checkout",
        db_path=db,
    )

    boundary = read_delivery_boundary(wo_id, db_path=db)
    archive = boundary["checkout_binding_history"][-1]["failed_review_archive"]
    owned_archive = boundary["checkout_binding_history"][-1]["owned_commits_archive"]
    assert get_wo_artifact(wo_id, "report", instance_key=archive, db_path=db) == failed
    assert get_wo_artifact(wo_id, "report", instance_key=owned_archive, db_path=db) == old_owned
    assert get_wo_artifact(wo_id, "review_verdict", db_path=db) == failed
    assert read_owned_commits(wo_id, db_path=db) == [head]


def test_passing_review_rebase_requires_explicit_supersession(db, tmp_path):
    from core.work_orders import artifacts
    from core.work_orders.artifacts import get_wo_artifact, set_wo_artifact
    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.range_attribution import read_owned_commits

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    old_head = _second_commit(checkout)
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=old_head,
        reason="Bind the original reviewed checkout and its completed range",
        db_path=db,
    )
    passed = '{"passed": true, "review": "original range"}'
    assert set_wo_artifact(wo_id, "review_verdict", passed, db_path=db)
    assert set_wo_artifact(
        wo_id,
        "report",
        json.dumps({"commits": [old_head]}),
        instance_key="owned_commits",
        db_path=db,
    )

    def git(root: Path, *args: str) -> str:
        result = subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@e", *args],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=True,
        )
        return result.stdout.strip()

    (repo / "neighbor.txt").write_text("new main content", encoding="utf-8")
    git(repo, "add", "neighbor.txt")
    git(repo, "commit", "-qm", "neighbor")
    new_base = git(repo, "rev-parse", "HEAD")
    original_branch = git(repo, "symbolic-ref", "--short", "HEAD")
    git(checkout, "rebase", original_branch)
    new_head = git(checkout, "rev-parse", "HEAD")
    assert old_head != new_head
    kwargs = dict(
        checkout=checkout,
        base_commit=new_base,
        end_commit=new_head,
        reason="Rebased onto new main after the first independent review",
        db_path=db,
    )
    with pytest.raises(ValueError, match="passing or uncertain review"):
        bind_delivery_checkout(wo_id, **kwargs)
    assert get_wo_artifact(wo_id, "review_verdict", db_path=db) == passed

    real_write = artifacts.set_wo_artifact

    def fail_after_archive(*args, **options):
        if len(args) > 1 and args[1] == "review_verdict":
            raise OSError("injected failure while invalidating review")
        return real_write(*args, **options)

    with patch("core.work_orders.artifacts.set_wo_artifact", side_effect=fail_after_archive):
        with pytest.raises(OSError, match="injected failure"):
            bind_delivery_checkout(wo_id, supersede_review=True, **kwargs)
    assert get_wo_artifact(wo_id, "review_verdict", db_path=db) == passed
    old_boundary = read_delivery_boundary(wo_id, db_path=db)
    assert old_boundary["start_commit"] == base and old_boundary["end_commit"] == old_head
    assert read_owned_commits(wo_id, db_path=db) == [old_head]

    bind_delivery_checkout(wo_id, supersede_review=True, **kwargs)
    boundary = read_delivery_boundary(wo_id, db_path=db)
    archive = boundary["checkout_binding_history"][-1]["superseded_review_archive"]
    assert get_wo_artifact(wo_id, "report", instance_key=archive, db_path=db) == passed
    current = json.loads(get_wo_artifact(wo_id, "review_verdict", db_path=db))
    assert current["passed"] is False and "requires review" in current["reason"]
    assert boundary["start_commit"] == new_base and boundary["end_commit"] == new_head
    assert read_owned_commits(wo_id, db_path=db) == [new_head]


def test_bind_checkout_cli_requires_supersede_flag(tmp_path, monkeypatch):
    from interfaces.cli.commands import work_order_dispatch
    from interfaces.cli.ds import build_parser

    captured = []
    monkeypatch.setattr(
        "interfaces.cli.commands.work_order_lifecycle._work_order_bind_checkout",
        lambda **kwargs: captured.append(kwargs) or 0,
    )
    common = [
        "work-order",
        "bind-checkout",
        "wo-id",
        "--checkout",
        str(tmp_path),
        "--base",
        "a" * 40,
        "--end",
        "b" * 40,
        "--reason",
        "The reviewed commit range changed after a rebase",
    ]
    for extra in ([], ["--supersede-review"]):
        args = build_parser().parse_args([*common, *extra])
        assert (
            work_order_dispatch.dispatch(
                args,
                source_root=tmp_path,
                dream_studio_home=None,
            )
            == 0
        )
    assert [call["supersede_review"] for call in captured] == [False, True]


@pytest.mark.parametrize("neighbor_owned", [True, False])
def test_checkout_correction_does_not_claim_merged_neighbor_commits(db, tmp_path, neighbor_owned):
    from core.work_orders.artifacts import set_wo_artifact
    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.range_attribution import read_owned_commits, record_commit_ownership

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    ours = _second_commit(checkout, content="our checkout change")
    (repo / "neighbor.txt").write_text("neighbor", encoding="utf-8")
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@e",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@e",
    }

    def git(root, *args):
        result = subprocess.run(
            ["git", *args],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    git(repo, "add", "neighbor.txt")
    git(repo, "commit", "-qm", "neighbor work order")
    neighbor = git(repo, "rev-parse", "HEAD")
    git(checkout, "merge", "--no-ff", "-m", "integrate neighbor", neighbor)
    head = git(checkout, "rev-parse", "HEAD")

    wo_id = _wo_with_boundary(db, repo, "a.txt")
    neighbor_wo = _wo_with_boundary(db, repo, "neighbor.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    if neighbor_owned:
        assert set_wo_artifact(
            neighbor_wo,
            "report",
            json.dumps({"commits": [neighbor]}),
            instance_key="owned_commits",
            db_path=db,
        )
    assert set_wo_artifact(wo_id, "review_verdict", '{"passed": false}', db_path=db)
    assert set_wo_artifact(
        wo_id,
        "report",
        json.dumps({"commits": [base]}),
        instance_key="owned_commits",
        db_path=db,
    )

    bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=head,
        reason="The reviewed checkout absorbed a separately owned branch",
        db_path=db,
    )
    owned = read_owned_commits(wo_id, db_path=db)
    assert ours in owned and head in owned
    assert neighbor not in owned
    assert record_commit_ownership(wo_id, repo_root=checkout, db_path=db, since=base) == []
    assert neighbor not in read_owned_commits(wo_id, db_path=db)


def test_checkout_correction_refuses_unreadable_neighbor_ownership(db, tmp_path, monkeypatch):
    import sqlite3

    from core.work_orders.artifacts import set_wo_artifact
    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.range_attribution import (
        CommitOwnershipNotRecorded,
        _ownership_index,
        record_commit_ownership,
    )

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    head = _second_commit(checkout)
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    assert set_wo_artifact(wo_id, "review_verdict", '{"passed": false}', db_path=db)
    assert set_wo_artifact(
        wo_id,
        "report",
        json.dumps({"commits": [base]}),
        instance_key="owned_commits",
        db_path=db,
    )
    real_connect = sqlite3.connect

    def reject_readonly(database, *args, **kwargs):
        if "mode=ro" in str(database):
            raise sqlite3.OperationalError("read-only ownership unavailable")
        return real_connect(database, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", reject_readonly)
        with pytest.raises(CommitOwnershipNotRecorded, match="ownership could not be read"):
            _ownership_index(db, wo_id, strict=True)

    def unreadable_index(*_args, strict=False):
        assert strict
        raise CommitOwnershipNotRecorded("other work order ownership could not be read")

    monkeypatch.setattr("core.work_orders.range_attribution._ownership_index", unreadable_index)
    with pytest.raises(CommitOwnershipNotRecorded, match="ownership could not be read"):
        bind_delivery_checkout(
            wo_id,
            checkout=checkout,
            base_commit=base,
            end_commit=head,
            reason="The first review used an unrelated checkout",
            db_path=db,
        )
    with pytest.raises(CommitOwnershipNotRecorded, match="ownership could not be read"):
        record_commit_ownership(wo_id, repo_root=checkout, db_path=db, since=base)


def test_ownership_index_refuses_malformed_neighbor_artifact(db, tmp_path):
    from core.work_orders.artifacts import set_wo_artifact
    from core.work_orders.range_attribution import (
        CommitOwnershipNotRecorded,
        _ownership_index,
    )

    repo, _ = _git_repo(tmp_path / "repo")
    mine = _wo_with_boundary(db, repo, "a.txt")
    neighbor = _wo_with_boundary(db, repo, "neighbor.txt")
    assert set_wo_artifact(
        neighbor,
        "report",
        "{invalid",
        instance_key="owned_commits",
        db_path=db,
    )
    with pytest.raises(CommitOwnershipNotRecorded, match="ownership is unreadable"):
        _ownership_index(db, mine, strict=True)


def test_attributed_review_refuses_unreadable_neighbor_ownership(db, tmp_path, monkeypatch):
    from core.work_orders.range_attribution import (
        CommitOwnershipNotRecorded,
        attribute_range,
    )

    repo, base = _git_repo(tmp_path / "repo")
    _second_commit(repo)

    def unreadable_index(*_args, strict=False):
        assert strict
        raise CommitOwnershipNotRecorded("other work order ownership could not be read")

    monkeypatch.setattr("core.work_orders.range_attribution._ownership_index", unreadable_index)
    with pytest.raises(CommitOwnershipNotRecorded, match="ownership could not be read"):
        attribute_range("wo-mine", f"{base}..HEAD", repo_root=repo, db_path=db)


def test_pre_review_ownership_can_be_corrected_and_archived(db, tmp_path):
    from core.work_orders.artifacts import get_wo_artifact, set_wo_artifact
    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.delivery_boundary import read_delivery_boundary
    from core.work_orders.range_attribution import read_owned_commits

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    head = _second_commit(checkout)
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    old_owned = json.dumps({"commits": [base]})
    assert set_wo_artifact(wo_id, "report", old_owned, instance_key="owned_commits", db_path=db)

    bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=head,
        reason="The pre-review ownership came from the wrong checkout",
        db_path=db,
    )

    boundary = read_delivery_boundary(wo_id, db_path=db)
    archive = boundary["checkout_binding_history"][-1]["owned_commits_archive"]
    assert get_wo_artifact(wo_id, "report", instance_key=archive, db_path=db) == old_owned
    assert read_owned_commits(wo_id, db_path=db) == [head]
    assert get_wo_artifact(wo_id, "review_verdict", db_path=db) is None


def test_passing_review_still_blocks_checkout_rebinding(db, tmp_path):
    from core.work_orders.artifacts import set_wo_artifact
    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.delivery_boundary import read_delivery_boundary

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    head = _second_commit(checkout)
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    assert set_wo_artifact(wo_id, "review_verdict", '{"passed": true}', db_path=db)

    with pytest.raises(ValueError, match="passing or uncertain"):
        bind_delivery_checkout(
            wo_id,
            checkout=checkout,
            base_commit=base,
            end_commit=head,
            reason="A passing review must stay on its exact checkout",
            db_path=db,
        )
    assert read_delivery_boundary(wo_id, db_path=db)["repo_root"] == str(repo.resolve())


def test_ci_repair_extends_only_same_checkout_and_invalidates_review(db, tmp_path):
    import sqlite3

    from core.work_orders.artifacts import get_wo_artifact, set_wo_artifact
    from core.work_orders.checkout_binding import bind_delivery_checkout
    from core.work_orders.delivery_boundary import read_delivery_boundary

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    reviewed_end = _second_commit(checkout)
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=reviewed_end,
        reason="Use the linked checkout for this work order",
        db_path=db,
    )
    prior_verdict = '{"passed": true, "head": "reviewed"}'
    assert set_wo_artifact(
        wo_id,
        "review_verdict",
        prior_verdict,
        db_path=db,
        generator="ds work-order verify",
        project_root=checkout,
    )
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE business_work_orders SET status = 'ci_issues' WHERE work_order_id = ?",
            (wo_id,),
        )
    repaired_end = _second_commit(checkout, content="CI repair")
    with pytest.raises(ValueError, match="same checkout and base"):
        bind_delivery_checkout(
            wo_id,
            checkout=repo,
            base_commit=base,
            end_commit=None,
            reason="A CI repair must stay in its reviewed checkout",
            db_path=db,
        )
    with pytest.raises(ValueError, match="same checkout and base"):
        bind_delivery_checkout(
            wo_id,
            checkout=checkout,
            base_commit=reviewed_end,
            end_commit=repaired_end,
            reason="A CI repair must retain the original base",
            db_path=db,
        )
    assert read_delivery_boundary(wo_id, db_path=db)["end_commit"] == reviewed_end
    bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=repaired_end,
        reason="CI failed on the reviewed commit and this descendant repairs it",
        db_path=db,
    )
    boundary = read_delivery_boundary(wo_id, db_path=db)
    archive = boundary["checkout_binding_history"][-1]["superseded_review_archive"]
    assert get_wo_artifact(wo_id, "report", instance_key=archive, db_path=db) == prior_verdict
    assert json.loads(get_wo_artifact(wo_id, "review_verdict", db_path=db))["passed"] is False
    assert boundary["end_commit"] == repaired_end
    next_repair = _second_commit(checkout, content="follow-up after a failed verification")
    bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=next_repair,
        reason="The prior verification found another repair needed after CI failure",
        db_path=db,
    )
    assert read_delivery_boundary(wo_id, db_path=db)["end_commit"] == next_repair


def test_ci_repair_recovers_end_outside_its_own_base(db, tmp_path):
    import sqlite3

    from core.work_orders.artifacts import get_wo_artifact, set_wo_artifact
    from core.work_orders.checkout_binding import bind_delivery_checkout

    repo, base = _git_repo(tmp_path / "repo")
    checkout = _linked_checkout(repo, tmp_path / "worktree")
    reviewed_end = _second_commit(checkout)
    wo_id = _wo_with_boundary(db, repo, "a.txt")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=reviewed_end,
        reason="Bind the reviewed work to its linked checkout",
        db_path=db,
    )
    failed_verdict = '{"passed": false, "reason": "old end is invalid"}'
    assert set_wo_artifact(wo_id, "review_verdict", failed_verdict, db_path=db)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE business_work_orders SET status = 'ci_issues' WHERE work_order_id = ?",
            (wo_id,),
        )

    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@e",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@e",
    }

    def git(*args: str) -> str:
        result = subprocess.run(
            ["git", *args],
            cwd=repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    git("switch", "--orphan", "unrelated")
    (repo / "unrelated.txt").write_text("unrelated", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "wrong checkout head")
    impossible_end = git("rev-parse", "HEAD")
    boundary = read_delivery_boundary(wo_id, db_path=db)
    boundary["end_commit"] = impossible_end
    assert set_wo_artifact(
        wo_id, "report", json.dumps(boundary), instance_key="delivery_boundary", db_path=db
    )

    repaired_end = _second_commit(checkout, content="fix after failed review")
    bind_delivery_checkout(
        wo_id,
        checkout=checkout,
        base_commit=base,
        end_commit=repaired_end,
        reason="Replace an end outside its recorded base after failed review",
        db_path=db,
    )
    corrected = read_delivery_boundary(wo_id, db_path=db)
    assert corrected["end_commit"] == repaired_end
    assert corrected["checkout_binding_history"][-1]["end_commit"] == impossible_end
    archive = corrected["checkout_binding_history"][-1]["superseded_review_archive"]
    assert get_wo_artifact(wo_id, "report", instance_key=archive, db_path=db) == failed_verdict


def test_ci_repair_commit_probes_reject_malformed_recorded_shas(tmp_path, monkeypatch):
    import core.work_orders.checkout_binding as binding

    def reject_git_call(*_args, **_kwargs):
        pytest.fail("a malformed recorded SHA reached a Git subprocess")

    monkeypatch.setattr(binding.subprocess, "run", reject_git_call)
    valid = "a" * 40
    for malformed in ("--help", "-bad", "deadbeef", None, 123):
        assert binding._commit_exists(tmp_path, malformed) is False
        assert binding._commit_descends_from(tmp_path, malformed, valid) is False
        assert binding._commit_descends_from(tmp_path, valid, malformed) is False


# ── Recording ──────────────────────────────────────────────────────────────────


def test_the_start_commit_is_recorded_and_readable(db, tmp_path):
    repo, head = _git_repo(tmp_path / "repo")
    wo_id = str(uuid.uuid4())

    boundary = record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    assert boundary["start_commit"] == head
    assert boundary["recorded"] is True

    read_back = read_delivery_boundary(wo_id, db_path=db)
    assert read_back is not None
    assert read_back["start_commit"] == head
    assert read_back["started_at"]


def test_the_range_needs_no_commit_message_convention(db, tmp_path):
    """The whole point: the locator is the recorded sha, not a grep for the uuid."""
    repo, head = _git_repo(tmp_path / "repo")
    wo_id = str(uuid.uuid4())
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)

    expr, reason = boundary_commit_range(wo_id, db_path=db)
    # WO-BOUNDARY-OPEN-END: this range has NO recorded end, so it runs to a
    # moving HEAD and now says so. Asserting `reason is None` read as though
    # the range were tight when it was open by construction -- measured at
    # 217,524 chars of three other work orders' changes on 3e6cf265.
    assert reason and "no recorded end" in reason
    assert expr == f"{head}..HEAD"
    # Nothing in the range refers to the work order at all.
    assert wo_id not in expr


# ── The cases that broke the grep ──────────────────────────────────────────────


def test_a_non_git_project_records_absence_with_a_reason(db, tmp_path):
    """A boundary that exists with start_commit=None ("no git here") is a
    different fact from no boundary at all ("we never looked")."""
    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()
    wo_id = str(uuid.uuid4())

    boundary = record_delivery_boundary(wo_id, repo_root=not_a_repo, db_path=db)
    assert boundary["start_commit"] is None
    assert boundary["start_commit_reason"], "absence must be recorded WITH its reason"

    expr, reason = boundary_commit_range(wo_id, db_path=db)
    assert expr is None
    assert reason and "no commit range" in reason


def test_no_boundary_at_all_is_distinguishable_from_a_recorded_absence(db):
    """A WO that started before boundaries were stamped must not look like a
    non-git project — the first says fall back to the old locator, the second
    says this repo has no commits to range over."""
    assert read_delivery_boundary(str(uuid.uuid4()), db_path=db) is None

    expr, reason = boundary_commit_range(str(uuid.uuid4()), db_path=db)
    assert expr is None
    assert reason and "no delivery boundary recorded" in reason


def test_git_unavailable_does_not_prevent_recording(db, tmp_path):
    """Refusing to start work over a bookkeeping failure would be a worse defect
    than the one this fixes."""
    wo_id = str(uuid.uuid4())
    with patch("subprocess.run", side_effect=FileNotFoundError("git")):
        boundary = record_delivery_boundary(wo_id, repo_root=tmp_path, db_path=db)
    assert boundary["start_commit"] is None
    assert boundary["start_commit_reason"] == "git not installed"
    assert boundary["recorded"] is True, "the absence itself is still recorded"


def test_a_failed_artifact_write_is_reported_not_raised(db, tmp_path):
    repo, _ = _git_repo(tmp_path / "repo")
    wo_id = str(uuid.uuid4())
    with patch(
        "core.work_orders.artifacts.set_wo_artifact", side_effect=RuntimeError("db exploded")
    ):
        boundary = record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    assert boundary["recorded"] is False
    assert "db exploded" in boundary["record_error"]
    assert boundary["start_commit"], "the sha was still read even though storing failed"


def test_a_corrupt_boundary_reads_as_absent_rather_than_raising(db, tmp_path):
    wo_id = str(uuid.uuid4())
    from core.work_orders.artifacts import set_wo_artifact

    set_wo_artifact(
        wo_id,
        "report",
        "not json at all",
        instance_key="delivery_boundary",
        db_path=db,
        generator="test",
    )
    assert read_delivery_boundary(wo_id, db_path=db) is None
    expr, reason = boundary_commit_range(wo_id, db_path=db)
    assert expr is None and reason


# ── Wired into start ───────────────────────────────────────────────────────────


def test_start_work_order_stamps_the_boundary(db, tmp_path):
    """Driven through the real start path — a boundary recorded only by a direct
    call to the helper would leave the production flow unpinned."""
    from core.work_orders.start_main import start_work_order

    repo, head = _git_repo(tmp_path / "repo")
    project_id, wo_id = str(uuid.uuid4()), str(uuid.uuid4())
    now = "2026-08-20T00:00:00+00:00"

    import sqlite3

    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO business_projects"
        " (project_id, name, description, status, created_at, updated_at, project_path)"
        " VALUES (?,?,?,?,?,?,?)",
        (project_id, "P", "", "active", now, now, str(repo)),
    )
    conn.execute(
        "INSERT INTO business_work_orders"
        " (work_order_id, project_id, milestone_id, title, description, work_order_type,"
        "  status, created_at, updated_at) VALUES (?,?,NULL,'WO','d','infrastructure','created',?,?)",
        (wo_id, project_id, now, now),
    )
    conn.commit()
    conn.close()

    from unittest.mock import MagicMock

    fake_paths = MagicMock()
    fake_paths.sqlite_path = db
    fake_paths.dream_studio_home = tmp_path
    with patch("interfaces.cli.ds.resolve_installed_runtime_paths", return_value=fake_paths):
        result = start_work_order(
            work_order_id=wo_id,
            source_root=tmp_path,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
            accept_no_brief=True,
        )
    assert result.get("ok") is True, result

    boundary = read_delivery_boundary(wo_id, db_path=db)
    assert boundary is not None, "start must stamp the boundary"
    assert boundary["start_commit"] == head, (
        "the boundary must be stamped against the WO's TARGET repo, not against "
        "whatever directory DS is running from"
    )


def test_the_boundary_payload_is_json_and_self_describing(db, tmp_path):
    """Stored under the existing multi-instance `report` kind — no new table, no
    migration. Readable without this module, so a future reader is not locked in."""
    repo, head = _git_repo(tmp_path / "repo")
    wo_id = str(uuid.uuid4())
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)

    from core.work_orders.artifacts import get_wo_artifact_envelope

    raw, envelope = get_wo_artifact_envelope(
        wo_id, "report", instance_key="delivery_boundary", db_path=db
    )
    assert raw is not None
    payload = json.loads(raw)
    assert payload["work_order_id"] == wo_id
    assert payload["start_commit"] == head
    assert payload["repo_root"] == str(repo)
    assert envelope, "the boundary carries provenance like every other gate artifact"


def test_start_reports_the_boundary_it_stamped(db, tmp_path):
    """A boundary recorded where nobody can see it is the
    engine-key-with-no-reader shape this milestone keeps finding."""
    from unittest.mock import MagicMock

    from core.work_orders.start_main import start_work_order

    repo, head = _git_repo(tmp_path / "repo")
    project_id, wo_id = str(uuid.uuid4()), str(uuid.uuid4())
    now = "2026-08-20T00:00:00+00:00"

    import sqlite3

    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO business_projects"
        " (project_id, name, description, status, created_at, updated_at, project_path)"
        " VALUES (?,?,?,?,?,?,?)",
        (project_id, "P", "", "active", now, now, str(repo)),
    )
    conn.execute(
        "INSERT INTO business_work_orders"
        " (work_order_id, project_id, milestone_id, title, description, work_order_type,"
        "  status, created_at, updated_at) VALUES (?,?,NULL,'WO','d','infrastructure','created',?,?)",
        (wo_id, project_id, now, now),
    )
    conn.commit()
    conn.close()

    fake_paths = MagicMock()
    fake_paths.sqlite_path = db
    fake_paths.dream_studio_home = tmp_path
    with patch("interfaces.cli.ds.resolve_installed_runtime_paths", return_value=fake_paths):
        result = start_work_order(
            work_order_id=wo_id,
            source_root=tmp_path,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
            accept_no_brief=True,
        )
    assert result["delivery_boundary"]["start_commit"] == head
    assert result["delivery_boundary"]["recorded"] is True
    # A clean stamp is quiet — the note exists for the failure case.
    assert "delivery_boundary_note" not in result


def test_start_says_so_when_no_boundary_could_be_stamped(db, tmp_path):
    """The case that matters most: verify will silently fall back to the uuid grep,
    so the operator has to be told why."""
    from unittest.mock import MagicMock

    from core.work_orders.start_main import start_work_order

    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    project_id, wo_id = str(uuid.uuid4()), str(uuid.uuid4())
    now = "2026-08-20T00:00:00+00:00"

    import sqlite3

    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO business_projects"
        " (project_id, name, description, status, created_at, updated_at, project_path)"
        " VALUES (?,?,?,?,?,?,?)",
        (project_id, "P", "", "active", now, now, str(plain)),
    )
    conn.execute(
        "INSERT INTO business_work_orders"
        " (work_order_id, project_id, milestone_id, title, description, work_order_type,"
        "  status, created_at, updated_at) VALUES (?,?,NULL,'WO','d','infrastructure','created',?,?)",
        (wo_id, project_id, now, now),
    )
    conn.commit()
    conn.close()

    fake_paths = MagicMock()
    fake_paths.sqlite_path = db
    fake_paths.dream_studio_home = tmp_path
    with patch("interfaces.cli.ds.resolve_installed_runtime_paths", return_value=fake_paths):
        result = start_work_order(
            work_order_id=wo_id,
            source_root=tmp_path,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
            accept_no_brief=True,
        )
    assert result["delivery_boundary"]["start_commit"] is None
    note = result.get("delivery_boundary_note") or ""
    assert "no start commit was stamped" in note
    assert "commit-message search" in note, "the operator must learn what verify will do instead"


# ── Working-tree layer (task 2) ────────────────────────────────────────────────


def _wo_with_boundary(db: Path, repo: Path, boundary: str | None) -> str:
    import sqlite3

    project_id, wo_id = str(uuid.uuid4()), str(uuid.uuid4())
    now = "2026-08-20T00:00:00+00:00"
    desc = f"Module boundary: {boundary}." if boundary else "No boundary declared here"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO business_projects"
        " (project_id, name, description, status, created_at, updated_at, project_path)"
        " VALUES (?,?,?,?,?,?,?)",
        (project_id, "P", "", "active", now, now, str(repo)),
    )
    conn.execute(
        "INSERT INTO business_work_orders"
        " (work_order_id, project_id, milestone_id, title, description, work_order_type,"
        "  status, created_at, updated_at) VALUES (?,?,NULL,'WO',?,'infrastructure','in_progress',?,?)",
        (wo_id, project_id, desc, now, now),
    )
    conn.commit()
    conn.close()
    return wo_id


def test_uncommitted_work_is_visible(db, tmp_path):
    """Work in progress is still delivered work — grading only committed state is
    why an uncommitted deliverable reads as nothing delivered."""
    from core.work_orders.delivery_boundary import working_tree_changes

    repo, _ = _git_repo(tmp_path / "repo")
    (repo / "core").mkdir()
    (repo / "core" / "thing.py").write_text("x = 1\n", encoding="utf-8")  # untracked
    (repo / "a.txt").write_text("modified\n", encoding="utf-8")  # tracked, dirty

    wo_id = _wo_with_boundary(db, repo, "core/")
    paths, reason = working_tree_changes(wo_id, repo_root=repo, db_path=db)
    assert reason is None
    assert "core/thing.py" in paths, "a brand-new module is exactly what a tracked-only diff misses"
    assert "a.txt" not in paths, "outside the declared boundary"


def test_dirty_files_outside_the_boundary_are_not_attributed(db, tmp_path):
    """The reverse hazard, and worse than the defect it fixes: sweeping in every
    unrelated dirty file would let a WO be certified by work it never did."""
    from core.work_orders.delivery_boundary import working_tree_changes

    repo, _ = _git_repo(tmp_path / "repo")
    (repo / "mine").mkdir()
    (repo / "mine" / "x.py").write_text("1\n", encoding="utf-8")
    (repo / "theirs").mkdir()
    (repo / "theirs" / "y.py").write_text("2\n", encoding="utf-8")

    wo_id = _wo_with_boundary(db, repo, "mine/")
    paths, reason = working_tree_changes(wo_id, repo_root=repo, db_path=db)
    assert reason is None
    assert paths == ["mine/x.py"], f"only the WO's own boundary: {paths}"


def test_no_declared_boundary_attributes_nothing_and_says_why(db, tmp_path):
    """Without a boundary there is no basis for attribution. Returning everything
    would be the certified-by-someone-else's-work failure; returning nothing
    silently would hide it."""
    from core.work_orders.delivery_boundary import working_tree_changes

    repo, _ = _git_repo(tmp_path / "repo")
    (repo / "z.py").write_text("1\n", encoding="utf-8")

    wo_id = _wo_with_boundary(db, repo, None)
    paths, reason = working_tree_changes(wo_id, repo_root=repo, db_path=db)
    assert paths == []
    assert reason and "declares no 'Module boundary:'" in reason


def test_a_clean_tree_is_empty_without_a_reason(db, tmp_path):
    """Nothing uncommitted is a real answer, not a failure to look."""
    from core.work_orders.delivery_boundary import working_tree_changes

    repo, _ = _git_repo(tmp_path / "repo")
    wo_id = _wo_with_boundary(db, repo, "core/")
    paths, reason = working_tree_changes(wo_id, repo_root=repo, db_path=db)
    assert paths == [] and reason is None


def test_git_unavailable_reports_a_reason_rather_than_claiming_clean(db, tmp_path):
    from core.work_orders.delivery_boundary import working_tree_changes

    repo, _ = _git_repo(tmp_path / "repo")
    wo_id = _wo_with_boundary(db, repo, "core/")
    with patch("subprocess.run", side_effect=FileNotFoundError("git")):
        paths, reason = working_tree_changes(wo_id, repo_root=repo, db_path=db)
    assert paths == []
    assert reason == "git not installed", "an unreadable tree must not read as a clean one"


def test_the_boundary_rule_is_the_enforcement_lib_s(db, tmp_path):
    """One boundary rule, one implementation. Two would let the on-edit hook and
    verify disagree about what a WO owns."""
    from core.work_orders import delivery_boundary as mod

    src = Path(mod.__file__).read_text(encoding="utf-8")
    assert "from runtime.lib.enforcement import boundary_globs" in src
    assert "from runtime.lib.enforcement import path_in_boundary" in src


def test_attribution_fails_closed_where_enforcement_fails_open(db, tmp_path):
    """The same predicate needs opposite defaults on either side of the boundary.

    runtime.lib.enforcement.path_in_boundary returns True for a path it cannot
    resolve — correct for the on-edit hook, whose job is to avoid BLOCKING an edit
    it cannot classify. For attribution that default is inverted: a path we cannot
    place must not be CLAIMED as this WO's delivery, or an unresolvable path
    silently certifies a WO with work it never did.

    Documented here because inheriting the wrong default is invisible: the reused
    helper would simply return more matches, and nothing would look broken.
    """
    from runtime.lib.enforcement import boundary_globs, path_in_boundary

    globs = boundary_globs("Module boundary: mine/.")
    assert globs == ["mine/"]
    # The helper's own behaviour, unchanged: an unplaceable path matches.
    assert path_in_boundary("theirs/y.py", "/definitely/not/here", globs) is True

    # Attribution must not inherit that. A file outside the boundary in a real
    # repo is excluded, and the caller resolves paths before asking.
    from core.work_orders.delivery_boundary import working_tree_changes

    repo, _ = _git_repo(tmp_path / "repo")
    (repo / "mine").mkdir()
    (repo / "mine" / "x.py").write_text("1\n", encoding="utf-8")
    (repo / "theirs").mkdir()
    (repo / "theirs" / "y.py").write_text("2\n", encoding="utf-8")
    wo_id = _wo_with_boundary(db, repo, "mine/")

    paths, reason = working_tree_changes(wo_id, repo_root=repo, db_path=db)
    assert paths == ["mine/x.py"], f"attribution must fail closed: {paths}"
    assert reason is None


# ── Boundary-file fallback (task 3): the layer that needs no VCS ───────────────


def test_boundary_content_is_readable_with_no_git_at_all(db, tmp_path):
    """The layer that makes this foolproof. A non-git target has no range and no
    history to grep, but the boundary files still exist and their content is what
    the WO delivered."""
    from core.work_orders.delivery_boundary import boundary_file_contents

    plain = tmp_path / "no-vcs"
    (plain / "core").mkdir(parents=True)
    (plain / "core" / "thing.py").write_text("def delivered():\n    return 1\n", encoding="utf-8")
    (plain / "unrelated.py").write_text("not mine\n", encoding="utf-8")

    wo_id = _wo_with_boundary(db, plain, "core/")
    text, reason = boundary_file_contents(wo_id, repo_root=plain, db_path=db)
    assert reason is None
    assert "def delivered()" in text
    assert "boundary file core/thing.py" in text
    assert "not mine" not in text, "content outside the boundary is not this WO's delivery"


def test_a_single_file_boundary_reads_that_file(db, tmp_path):
    from core.work_orders.delivery_boundary import boundary_file_contents

    plain = tmp_path / "one"
    (plain / "core").mkdir(parents=True)
    (plain / "core" / "x.py").write_text("MARKER = 1\n", encoding="utf-8")

    wo_id = _wo_with_boundary(db, plain, "core/x.py")
    text, reason = boundary_file_contents(wo_id, repo_root=plain, db_path=db)
    assert reason is None and "MARKER = 1" in text


def test_no_declared_boundary_has_nothing_to_read(db, tmp_path):
    from core.work_orders.delivery_boundary import boundary_file_contents

    plain = tmp_path / "nb"
    plain.mkdir()
    wo_id = _wo_with_boundary(db, plain, None)
    text, reason = boundary_file_contents(wo_id, repo_root=plain, db_path=db)
    assert text == ""
    assert reason and "declares no 'Module boundary:'" in reason


def test_a_missing_boundary_path_is_reported_not_silently_empty(db, tmp_path):
    """A boundary pointing at paths that do not exist is a finding about the WO —
    possibly work that was never done — not an empty read to shrug at."""
    from core.work_orders.delivery_boundary import boundary_file_contents

    plain = tmp_path / "gone"
    plain.mkdir()
    wo_id = _wo_with_boundary(db, plain, "core/never_created.py")
    text, reason = boundary_file_contents(wo_id, repo_root=plain, db_path=db)
    assert text == ""
    assert reason and "exist" in reason
    assert "core/never_created.py" in reason, "name the path that is missing"


def test_truncation_is_reported_as_partial(db, tmp_path):
    """A silently clipped fallback is a partial picture presented as a whole one."""
    from core.work_orders.delivery_boundary import _MAX_FALLBACK_FILES, boundary_file_contents

    plain = tmp_path / "many"
    (plain / "core").mkdir(parents=True)
    for i in range(_MAX_FALLBACK_FILES + 10):
        (plain / "core" / f"f{i}.py").write_text(f"X = {i}\n", encoding="utf-8")

    wo_id = _wo_with_boundary(db, plain, "core/")
    text, reason = boundary_file_contents(wo_id, repo_root=plain, db_path=db)
    assert text, "a truncated read still yields content"
    assert reason and "PARTIAL" in reason


def test_undecodable_bytes_do_not_break_the_read(db, tmp_path):
    """errors='replace' rather than a crash — the same lesson as the codec sweep:
    a reader that dies on odd bytes reports nothing about work that exists."""
    from core.work_orders.delivery_boundary import boundary_file_contents

    plain = tmp_path / "bytes"
    (plain / "core").mkdir(parents=True)
    (plain / "core" / "b.py").write_bytes(b"ok\x8d\xff done\n")

    wo_id = _wo_with_boundary(db, plain, "core/")
    text, reason = boundary_file_contents(wo_id, repo_root=plain, db_path=db)
    assert reason is None
    assert "ok" in text and "done" in text


# ── The locator (task 4): recorded state first, grep as reinforcement ──────────


def test_the_range_diff_is_the_primary_evidence(db, tmp_path):
    """A real commit made after start is found by RANGE, with no mention of the WO
    anywhere in the commit message."""
    from core.work_orders.delivery_boundary import boundary_diff_text, record_delivery_boundary

    repo, _ = _git_repo(tmp_path / "repo")
    wo_id = _wo_with_boundary(db, repo, "core/")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)

    # Land work AFTER the boundary, naming the WO nowhere.
    (repo / "core").mkdir()
    (repo / "core" / "feature.py").write_text("def shipped():\n    return 42\n", encoding="utf-8")
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@e",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@e",
    }
    for args in (["add", "."], ["commit", "-qm", "totally unrelated subject line"]):
        subprocess.run(
            ["git", *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=30,
        )

    text, note = boundary_diff_text(wo_id, repo_root=repo, db_path=db)
    assert text, f"the range must find the work: note={note}"
    assert "def shipped()" in text
    assert "commit range" in text
    assert wo_id not in text, "found without any reference to the work order at all"


def test_uncommitted_work_appears_when_there_is_no_commit(db, tmp_path):
    from core.work_orders.delivery_boundary import boundary_diff_text, record_delivery_boundary

    repo, _ = _git_repo(tmp_path / "repo")
    wo_id = _wo_with_boundary(db, repo, "core/")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)

    (repo / "core").mkdir()
    (repo / "core" / "wip.py").write_text("draft = True\n", encoding="utf-8")

    text, _note = boundary_diff_text(wo_id, repo_root=repo, db_path=db)
    assert text and "core/wip.py" in text
    assert "module boundary" in text


def test_the_no_vcs_floor_is_used_only_when_nothing_else_exists(db, tmp_path):
    """Content shows current state rather than the change, so it must never
    displace a diff that exists."""
    from core.work_orders.delivery_boundary import boundary_diff_text

    plain = tmp_path / "no-vcs"
    (plain / "core").mkdir(parents=True)
    (plain / "core" / "only.py").write_text("FLOOR = 1\n", encoding="utf-8")
    wo_id = _wo_with_boundary(db, plain, "core/")

    text, _note = boundary_diff_text(wo_id, repo_root=plain, db_path=db)
    assert text and "FLOOR = 1" in text
    assert "boundary file core/only.py" in text


def test_nothing_delivered_is_reported_as_a_finding_not_as_missing_metadata(db, tmp_path):
    """The only honest 'nothing to look at': every layer empty. That is a finding
    about the WORK, not the metadata artifact 'unreviewable' used to mean."""
    from core.work_orders.delivery_boundary import boundary_diff_text, record_delivery_boundary

    repo, _ = _git_repo(tmp_path / "repo")
    wo_id = _wo_with_boundary(db, repo, "core/")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    # No commits after start, nothing uncommitted, boundary path never created.
    text, note = boundary_diff_text(wo_id, repo_root=repo, db_path=db)
    assert text is None
    assert note, "an empty result must always say why"


def test_caveats_are_carried_so_a_partial_view_is_never_presented_as_whole(db, tmp_path):
    from core.work_orders.delivery_boundary import boundary_diff_text

    plain = tmp_path / "nb"
    plain.mkdir()
    wo_id = _wo_with_boundary(db, plain, None)  # no boundary declared
    text, note = boundary_diff_text(wo_id, repo_root=plain, db_path=db)
    assert text is None
    assert note and "Module boundary" in note


# ── No false-unreviewable (task 5) ─────────────────────────────────────────────


def test_the_unreviewable_message_names_every_layer_it_tried(db, tmp_path, monkeypatch):
    """The old wording — "no commits found referencing <id> or '<title>'" — blamed
    the WORK for a bookkeeping miss, sending an operator to look for commits when
    the real problem was often that nothing had recorded where to look. Those two
    have opposite remedies, so the message has to distinguish them.
    """
    import sqlite3
    from unittest.mock import MagicMock

    from core.work_orders.verify_main import verify_work_order

    repo, _ = _git_repo(tmp_path / "repo")
    project_id, wo_id = str(uuid.uuid4()), str(uuid.uuid4())
    now = "2026-08-20T00:00:00+00:00"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO business_projects"
        " (project_id, name, description, status, created_at, updated_at, project_path)"
        " VALUES (?,?,?,?,?,?,?)",
        (project_id, "P", "", "active", now, now, str(repo)),
    )
    conn.execute(
        "INSERT INTO business_work_orders"
        " (work_order_id, project_id, milestone_id, title, description, work_order_type,"
        "  status, created_at, updated_at)"
        " VALUES (?,?,NULL,'Nothing was delivered here','no boundary','infrastructure',"
        "         'in_progress',?,?)",
        (wo_id, project_id, now, now),
    )
    conn.execute(
        "INSERT INTO business_tasks"
        " (task_id, work_order_id, project_id, title, description, status, created_at, updated_at)"
        " VALUES (?,?,?,'t','d','complete',?,?)",
        (str(uuid.uuid4()), wo_id, project_id, now, now),
    )
    conn.commit()
    conn.close()

    monkeypatch.delenv("DREAM_STUDIO_VERIFY_MOCK", raising=False)
    fake_paths = MagicMock()
    fake_paths.sqlite_path = db
    fake_paths.dream_studio_home = tmp_path
    with patch("interfaces.cli.ds.resolve_installed_runtime_paths", return_value=fake_paths):
        result = verify_work_order(
            work_order_id=wo_id,
            source_root=repo,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
        )

    summary = (result.get("summary") or "") + (result.get("warning") or "")
    assert "unreviewable" in summary
    # It must name what was tried, not just what was not found.
    assert "recorded delivery boundary" in summary
    assert "executable checks" in summary
    # And it must offer the two distinct remedies.
    assert "where it landed" in summary
    assert "re-start the work order" in summary


def test_the_locator_is_a_fallback_chain_not_a_concatenation():
    """The recorded range REPLACES the commit grep; it is never joined to it.

    THIS TEST HAS BEEN WRONG TWICE, and the second way was worse.

    First it grepped verify_work_order's SOURCE for "_boundary_diff or
    _collect_git_commits(". A refactor rewrote that `or` into an if/else without touching
    the behaviour, and the guard broke -- a source-text assertion cannot tell a rewrite
    from a regression.

    Then I replaced it with one that patched verify_git.collect_union_evidence and called
    delivery_boundary.boundary_diff_text -- which is NOT the function that chooses. The
    patched collector was never reachable from that call, so `assert called == []` could
    not fail under any code change. I described that as the stronger version. This work
    order's own independent review caught it.

    The choice now lives in verify_git.choose_locator, so it can be driven directly and
    the assertion can actually fail: the collector here raises, and reaching it fails the
    test rather than passing it.

    Concatenating both was tried and rejected -- for any work order whose commits DO
    mention it, both layers return the same commits and the grader input roughly doubles,
    a universal cost for a conditional benefit against a budget that already timed a
    grader out at 360s on 217,524 chars.
    """
    from core.work_orders.verify_git import choose_locator

    def _must_not_run():
        raise AssertionError(
            "the commit grep ran while the recorded range had content -- the range must "
            "REPLACE it, not be concatenated with it"
        )

    _range = "=== commit range ===" + chr(10) + "diff --git a/x b/x"
    diff, provenance, layer = choose_locator(_range, _must_not_run)

    assert diff.startswith("=== commit range ==="), "the range must be the locator"
    assert provenance == [], "no roots were searched, so none may be claimed"
    assert layer == "recorded_delivery_boundary"


def test_the_grep_runs_only_when_the_range_is_empty():
    """The other half: a fallback that never fires is not a fallback."""
    from core.work_orders.verify_git import choose_locator

    diff, provenance, layer = choose_locator(None, lambda: ("grep found this", ["a-root"]))

    assert diff == "grep found this"
    assert provenance == ["a-root"], "the union collector's provenance must survive"
    assert layer == "commit_search_union"


def test_neither_locator_reports_none_rather_than_empty():
    """None means "no evidence" and must never read as a certified pass or an auto-zero."""
    from core.work_orders.verify_git import choose_locator

    diff, _provenance, layer = choose_locator(None, lambda: (None, []))
    assert diff is None
    assert layer == "none"


# -- WO-BOUNDARY-OPEN-END: a boundary needs an end -----------------------------


def _second_commit(root: Path, *, content: str = "not this work order") -> str:
    """Add a commit AFTER the work order's own change, the way later work lands."""
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@e",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@e",
    }

    def git(*args: str) -> str:
        out = subprocess.run(
            ["git", *args],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=30,
        )
        assert out.returncode == 0, f"git {args}: {out.stderr}"
        return out.stdout.strip()

    (root / "someone_elses_work.txt").write_text(content, encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "a later work order")
    return git("rev-parse", "HEAD")


def test_a_finished_work_order_records_its_end_commit(db, tmp_path):
    """Without an end the range is unbounded BY CONSTRUCTION -- there is nothing to stop
    it, not merely nothing stopping it today."""
    from core.work_orders.delivery_boundary import record_delivery_boundary_end

    root, _ = _git_repo(tmp_path / "repo")
    wo = str(uuid.uuid4())
    record_delivery_boundary(wo, repo_root=root, db_path=db)

    end_sha = _second_commit(root)
    result = record_delivery_boundary_end(wo, repo_root=root, db_path=db)

    assert result.get("end_recorded") is True, f"end not stored: {result}"
    stored = read_delivery_boundary(wo, db_path=db)
    assert stored["end_commit"] == end_sha
    assert stored["ended_at"], "an end with no timestamp cannot be audited"
    assert stored["start_commit"], "stamping an end must not lose the start"


def test_a_finished_boundary_does_not_range_to_head(db, tmp_path):
    """THE DEFECT. Measured on work order 3e6cf265, whose change merged in PR #682: its
    range was 84d26359..HEAD with HEAD thirteen commits later, assembling 217,524 chars of
    three other work orders' changes and timing the grader out at 360s twice. Pinned to
    the merge it actually landed in, the same evidence was 30,149 chars.
    """
    from core.work_orders.delivery_boundary import record_delivery_boundary_end

    root, start = _git_repo(tmp_path / "repo")
    wo = str(uuid.uuid4())
    record_delivery_boundary(wo, repo_root=root, db_path=db)
    end_sha = record_delivery_boundary_end(wo, repo_root=root, db_path=db)["end_commit"]

    # Later work lands AFTER this work order finished.
    later = _second_commit(root)
    assert later != end_sha, "precondition: HEAD has moved past this work order"

    expr, why = boundary_commit_range(wo, db_path=db)

    assert expr == f"{start}..{end_sha}", expr
    assert "HEAD" not in expr, "a finished work order must not range to a moving HEAD"
    assert why is None, "a pinned range carries no open-range caveat"


def test_an_unknown_end_is_reported_not_assumed(db, tmp_path):
    """A work order that finished before end stamping existed has no end. Ranging to HEAD
    is then the only option -- but the caller must be TOLD, because the alternative is a
    range that quietly includes later work while reading as tight.

    In-progress work is the case where ..HEAD is genuinely right, and it is not a fallback:
    the work order is still moving, so HEAD is its end.
    """
    root, start = _git_repo(tmp_path / "repo")
    wo = str(uuid.uuid4())
    record_delivery_boundary(wo, repo_root=root, db_path=db)

    expr, why = boundary_commit_range(wo, db_path=db)

    assert expr == f"{start}..HEAD"
    assert why, "an open range with no caveat is the defect this work order exists to fix"
    assert "no recorded end" in why
    assert "may include work done after" in why


def test_stamping_an_end_on_a_work_order_with_no_boundary_says_so(db, tmp_path):
    """A work order that started before boundaries were stamped has nothing to close.
    Reporting that beats inventing a boundary, which would assert a range nobody recorded.
    """
    from core.work_orders.delivery_boundary import record_delivery_boundary_end

    root, _ = _git_repo(tmp_path / "repo")
    result = record_delivery_boundary_end(str(uuid.uuid4()), repo_root=root, db_path=db)

    assert result.get("recorded") is False
    assert "no delivery boundary to close" in result.get("reason", "")


def test_the_open_range_caveat_reaches_the_caller(db, tmp_path):
    """A caveat computed and dropped is the same defect as a value stored nowhere.

    boundary_diff_text read `why` ONLY when there was no usable range, so a warning
    arriving alongside a working range reached no reader. The open-range warning is
    exactly that shape: it comes back WITH a valid expression.
    """
    from core.work_orders.delivery_boundary import boundary_diff_text

    root, _ = _git_repo(tmp_path / "repo")
    wo = str(uuid.uuid4())
    record_delivery_boundary(wo, repo_root=root, db_path=db)
    _second_commit(root)

    _text, note = boundary_diff_text(wo, repo_root=root, db_path=db)

    assert note, "the open-range caveat must reach the caller"
    assert "no recorded end" in note


# -- The ordering is the point (found by this work order's own review) ---------


def test_the_end_is_stamped_before_close_grades_anything():
    """THE FIRST CUT PUT THE STAMP WHERE IT COULD NOT HELP.

    close_work_order stamped the end after mutating status -- roughly 300 lines below the
    auto-verify -- so the verify that GATES the close still graded an unbounded
    `<start>..HEAD` range. That is the exact failure mode this work order exists to remove,
    reproduced inside its own fix. Its independent review named it: "close runs verify
    (:234) long before it stamps (:528)".

    Asserted on source ORDER rather than behaviour because the ordering IS the property;
    a behavioural test would need a full close with graders to observe it.

    THE LOCATOR IS THE STATEMENT, NOT THE LITERAL. This found the mutation by searching
    for `SET status = 'closed'`, and WO 1364e05e routed that write through the status
    vocabulary -- the literal became a bound parameter, `source.index` raised
    ValueError, and the test broke on a change that altered nothing it cares about.
    Twice now a source-reading guard in this repo has been tied to text the refactor
    was always going to touch. The UPDATE statement is what this test is locating, so
    that is what it looks for.
    """
    source = Path("core/work_orders/close_main.py").read_text(encoding="utf-8")
    # The operator-message close writes status and does not grade. The order this
    # test holds is the order inside the gate close, which is the one that verifies.
    start = source.index("def close_work_order(")
    nxt = source.find("\ndef ", start + 1)
    source = source[start:] if nxt < 0 else source[start:nxt]

    stamp = source.index("record_delivery_boundary_end")
    verify = source.index("_verify_wo(")
    mutate = source.index("UPDATE business_work_orders")

    assert stamp < verify, (
        "the boundary end must be pinned BEFORE the auto-verify, or the verify that gates "
        "this close grades an unbounded range"
    )
    assert stamp < mutate, "and before the status mutation"
    whole = Path("core/work_orders/close_main.py").read_text(encoding="utf-8")
    assert (
        whole.count("record_delivery_boundary_end(") == 1
    ), "one call site -- two would let the close stamp twice and disagree with itself"


def test_the_final_task_done_also_pins_the_boundary(db, tmp_path):
    """THE SECOND HALF, which task 1 named and I first shipped without.

    A work order is routinely verified BEFORE it is closed -- `ds work-order verify` is a
    separate command an operator runs to decide whether to close at all. Without a stamp at
    the last task-done, that verify still grades every commit since the work order started.
    """
    import sqlite3

    from core.work_orders.delivery_boundary import (
        read_delivery_boundary,
        record_delivery_boundary,
    )
    from core.work_orders.mutations import mark_task_done

    root, _ = _git_repo(tmp_path / "repo")
    project_id, wo_id = str(uuid.uuid4()), str(uuid.uuid4())
    t1, t2 = str(uuid.uuid4()), str(uuid.uuid4())
    now = "2026-08-28T00:00:00+00:00"

    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO business_projects"
        " (project_id, name, description, status, created_at, updated_at, project_path)"
        " VALUES (?,?,?,?,?,?,?)",
        (project_id, "P", "", "active", now, now, str(root)),
    )
    conn.execute(
        "INSERT INTO business_work_orders"
        " (work_order_id, project_id, milestone_id, title, description, work_order_type,"
        "  status, created_at, updated_at)"
        " VALUES (?,?,NULL,'WO','d','infrastructure','in_progress',?,?)",
        (wo_id, project_id, now, now),
    )
    for tid, title in ((t1, "first"), (t2, "second")):
        conn.execute(
            "INSERT INTO business_tasks"
            " (task_id, work_order_id, project_id, title, description, status,"
            "  created_at, updated_at) VALUES (?,?,?,?,'d','pending',?,?)",
            (tid, wo_id, project_id, title, now, now),
        )
    conn.commit()
    conn.close()

    record_delivery_boundary(wo_id, repo_root=root, db_path=db)
    assert not read_delivery_boundary(wo_id, db_path=db).get("end_commit")

    # mark_task_done derives its db from dream_studio_home; the `db` fixture lives at
    # tmp_path/state/studio.db, which is exactly what _require_db resolves to.
    mark_task_done(
        work_order_id=wo_id, task_id=t1, source_root=tmp_path, dream_studio_home=tmp_path
    )
    assert not read_delivery_boundary(wo_id, db_path=db).get(
        "end_commit"
    ), "an earlier task-done is not the end of the work"

    # mark_task_done emits task.completed and the TaskProjection applies it. In this
    # fixture the projection cannot (FOREIGN KEY constraint failed -- the seeded rows
    # do not satisfy its parents), so t1's status would stay 'pending', the next call
    # would recount 2 remaining, and `remaining == 0` would never hold. Applying the
    # status here is what the projection would have done. Without this the test fails
    # for a reason that has nothing to do with the boundary -- verified by reproducing
    # the same flow outside pytest, where the stamp landed correctly.
    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE business_tasks SET status='complete' WHERE task_id=?", (t1,))
    conn.commit()
    conn.close()

    mark_task_done(
        work_order_id=wo_id, task_id=t2, source_root=tmp_path, dream_studio_home=tmp_path
    )
    boundary = read_delivery_boundary(wo_id, db_path=db)
    assert boundary.get("end_commit"), (
        "the LAST task-done must pin the end, or a pre-close verify grades an unbounded " "range"
    )


# -- WO 80c0e61b: a range is not an attribution ----------------------------------


def _repo(tmp_path: Path):
    """A tiny git repo with a linear history. Returns (root, [sha, ...] oldest first)."""
    import subprocess

    root = tmp_path / "repo"
    root.mkdir()
    run = lambda *a: subprocess.run(  # noqa: E731
        list(a),
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    run("git", "init", "-q")
    run("git", "config", "user.email", "t@example.com")
    run("git", "config", "user.name", "T")
    shas = []
    for i in range(6):
        (root / f"f{i}.txt").write_text(str(i), encoding="utf-8")
        run("git", "add", "-A")
        run("git", "commit", "-q", "-m", f"c{i}")
        shas.append(
            subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            ).stdout.strip()
        )
    return root, shas


def _own(db: Path, wo: str, shas: list) -> None:
    import json as _json

    from core.work_orders.artifacts import set_wo_artifact
    from core.work_orders.range_attribution import OWNERSHIP_KEY, OWNERSHIP_KIND

    set_wo_artifact(
        wo, OWNERSHIP_KIND, _json.dumps({"commits": shas}), instance_key=OWNERSHIP_KEY, db_path=db
    )


def test_a_range_containing_a_neighbours_commits_grades_only_its_own(db, tmp_path):
    """THE DEFECT, MEASURED. Work order 1db6de49's range 78b98c1a..38637543 held 10 commits
    belonging to 5 different work orders, because a delivery boundary is contiguous history
    and several work orders had landed on one branch. The grader read the whole diff and
    attributed every finding to one of them: 6 review rounds attached 9, then 29, then 66
    tasks — roughly 30 per run — while each round separately confirmed that work order's own
    tasks had landed. It could not converge.
    """
    from core.work_orders.range_attribution import attribute_range

    root, shas = _repo(tmp_path)
    mine, theirs = "wo-mine", "wo-theirs"
    _own(db, theirs, [shas[2], shas[3]])

    result = attribute_range(mine, f"{shas[0]}..{shas[5]}", repo_root=root, db_path=db)

    assert set(result.own) == {shas[1], shas[4], shas[5]}
    assert set(result.excluded) == {shas[2], shas[3]}
    assert all(wo == theirs for wo in result.excluded.values())


def test_an_overlapping_boundary_alone_never_excludes_a_commit(db, tmp_path):
    """MY FIRST FIX WAS ALSO WRONG, AND MEASURING IT IS WHAT SHOWED THAT.

    It excluded any commit inside another work order's closed boundary. Run against the
    real range that gave 10 -> 1 own, 9 excluded — and two of the nine were the work
    order's OWN commits, dropped because a neighbour's boundary spanned them.

    A boundary is a TIME WINDOW. Two work orders worked on in the same period have
    legitimately overlapping windows, so no subtraction over them can separate interleaved
    work: both windows genuinely contain both sets. A silently narrowed range is exactly as
    dishonest as a silently wide one, and harder to notice, because it hides work.
    """
    import json as _json

    from core.work_orders.artifacts import set_wo_artifact
    from core.work_orders.range_attribution import attribute_range

    root, shas = _repo(tmp_path)
    # A neighbour whose BOUNDARY spans the whole history but which claims no commits.
    set_wo_artifact(
        "wo-neighbour",
        "report",
        _json.dumps({"start_commit": shas[0], "end_commit": shas[5]}),
        instance_key="delivery_boundary",
        db_path=db,
    )

    result = attribute_range("wo-mine", f"{shas[0]}..{shas[5]}", repo_root=root, db_path=db)

    assert result.excluded == {}, (
        "an overlapping boundary excluded commits — interleaved work orders share windows, "
        "so this drops work that really does belong here"
    )
    assert len(result.own) == 5


def test_a_commit_this_work_order_also_claims_is_kept(db, tmp_path):
    """Two work orders can honestly touch the same commit. Dropping it would hide delivered
    work, so this work order's own record wins over a neighbour's."""
    from core.work_orders.range_attribution import attribute_range

    root, shas = _repo(tmp_path)
    _own(db, "wo-theirs", [shas[2], shas[3]])
    _own(db, "wo-mine", [shas[3]])

    result = attribute_range("wo-mine", f"{shas[0]}..{shas[5]}", repo_root=root, db_path=db)

    assert shas[3] in result.own, "a commit this work order claims was dropped"
    assert set(result.excluded) == {shas[2]}


def test_a_verdict_names_what_it_graded(db, tmp_path):
    """The failing verdicts carried graded_commits: [] while the range held 10 commits, so a
    reader could not tell a stale verdict from a live one, nor a wide range from a narrow
    one. The note has to say both counts and, when it did NOT narrow, why not."""
    from core.work_orders.range_attribution import attribute_range

    root, shas = _repo(tmp_path)

    wide = attribute_range("wo-mine", f"{shas[0]}..{shas[5]}", repo_root=root, db_path=db)
    assert "NOT narrowed" in wide.note
    assert "5" in wide.note, "the note must state how many commits are being graded"
    assert "branch neighbour" in wide.note, "and warn that they may not all belong here"

    _own(db, "wo-theirs", [shas[2]])
    narrow = attribute_range("wo-mine", f"{shas[0]}..{shas[5]}", repo_root=root, db_path=db)
    assert "narrowed" in narrow.note
    assert "4 of 5" in narrow.note
    assert "wo-theirs"[:8] in narrow.note, "the note must name who the excluded work belongs to"


def test_ownership_is_recorded_as_work_happens(db, tmp_path):
    """Ownership can only be captured while the work is happening — a commit's owner is not
    recoverable afterwards, which is why every historic range keeps its full width."""
    import subprocess

    from core.work_orders.range_attribution import read_owned_commits, record_commit_ownership

    root, shas = _repo(tmp_path)
    recorded = record_commit_ownership("wo-mine", repo_root=root, db_path=db, since=shas[2])
    assert recorded == [shas[3], shas[4], shas[5]], recorded
    assert read_owned_commits("wo-mine", db_path=db) == recorded

    # A second call after another commit appends only the new one.
    (root / "later.txt").write_text("x", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(root), capture_output=True)
    subprocess.run(["git", "commit", "-q", "-m", "later"], cwd=str(root), capture_output=True)
    again = record_commit_ownership("wo-mine", repo_root=root, db_path=db)
    assert len(again) == 1
    assert len(read_owned_commits("wo-mine", db_path=db)) == 4


def test_ownership_progress_skips_neighbor_on_shared_lineage(db, tmp_path):
    from core.work_orders.artifacts import set_wo_artifact
    from core.work_orders.range_attribution import read_owned_commits, record_commit_ownership

    repo, base = _git_repo(tmp_path / "repo")
    neighbor = _second_commit(repo)
    assert set_wo_artifact(
        "wo-neighbor",
        "report",
        json.dumps({"commits": [neighbor]}),
        instance_key="owned_commits",
        db_path=db,
    )
    assert record_commit_ownership("wo-mine", repo_root=repo, db_path=db, since=base) == []
    assert read_owned_commits("wo-mine", db_path=db) == []


def test_recording_ownership_never_breaks_the_work(db, tmp_path):
    """Best-effort by construction: finishing a task must not fail on bookkeeping. An
    unrecorded commit is merely unattributed, which keeps a range wide rather than wrong."""
    from core.work_orders.range_attribution import record_commit_ownership

    assert record_commit_ownership("wo-mine", repo_root=None, db_path=db) == []
    assert record_commit_ownership("wo-mine", repo_root=tmp_path / "nope", db_path=db) == []


def test_close_reports_bookkeeping_that_did_not_land(db, tmp_path, monkeypatch):
    """BEST-EFFORT MEANS THE CLOSE PROCEEDS, NOT THAT NOBODY IS TOLD.

    Both the boundary pin and the ownership record sat in ONE ``except Exception: pass``.
    Two consequences, both silent: a pin that raised skipped the ownership record
    entirely (they are unrelated operations), and neither failure reached the operator --
    while the comment directly above claimed a boundary that cannot be pinned "keeps its
    open range AND says so".

    It matters because the cost is deferred and invisible: an unrecorded boundary makes
    the NEXT verify grade a wider range than it should. ``mark_task_done`` already
    reports its equivalent as ``commit_ownership_error``; close was the quiet one.
    """
    from core.work_orders.close import close_work_order

    def _explode(*_a, **_kw):
        raise RuntimeError("authority unwritable")

    monkeypatch.setattr("core.work_orders.delivery_boundary.record_delivery_boundary_end", _explode)
    monkeypatch.setattr("core.work_orders.range_attribution.record_commit_ownership", _explode)

    repo, _ = _git_repo(tmp_path / "repo")
    wid = _wo_with_boundary(db, repo, "core/")
    # close accepts only pushed/ci_issues; `_wo_with_boundary` seeds `in_progress`, and
    # this test is about the bookkeeping report reaching a close, not about the phase.
    import sqlite3

    _conn = sqlite3.connect(str(db))
    _conn.execute(
        "UPDATE business_work_orders SET status = 'pushed' WHERE work_order_id = ?", (wid,)
    )
    _conn.commit()
    _conn.close()
    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    # force=True only to get PAST the gates to the code under test -- a hermetic WO has
    # no verdict and no affirmation, and this test is about the bookkeeping report, not
    # about the gates. It is not a claim that forcing is acceptable in real use.
    result = close_work_order(
        work_order_id=wid,
        source_root=tmp_path,
        dream_studio_home=tmp_path,
        skip_verify=True,
        force=True,
    )
    assert result.get("ok") is True, f"bookkeeping must not fail the close: {result}"
    # Each is reported separately, which is also what proves they no longer share a try:
    # under one block the second never ran and could not have an error to report.
    assert "delivery_boundary_error" in result, result
    assert "commit_ownership_error" in result, result


def test_ownership_that_could_not_be_stored_is_not_reported_as_recorded(db, tmp_path):
    """BEST-EFFORT IS ABOUT THE REPO, NOT ABOUT THE WRITE.

    Missing repo, no new commits: nothing to record, and ``[]`` is the honest answer --
    the test above pins that. A FAILED WRITE is different. ``[]`` there is
    indistinguishable from "this task produced no commits", so the shas are silently
    dropped and the attributed range stays wide forever, while the caller believes
    ownership was captured.

    An unrecorded commit keeps a range wide rather than wrong, which is why this does not
    fail the task -- but the caller has to be able to tell it happened.
    """
    import sqlite3

    import pytest as _pytest

    from core.work_orders.range_attribution import (
        CommitOwnershipNotRecorded,
        record_commit_ownership,
    )

    root, shas = _repo(tmp_path)
    conn = sqlite3.connect(str(db))
    conn.execute("DROP TABLE IF EXISTS business_work_order_artifacts")
    conn.commit()
    conn.close()

    with _pytest.raises(CommitOwnershipNotRecorded):
        record_commit_ownership("wo-mine", repo_root=root, db_path=db, since=shas[0])


# -- WO e439f287: ownership has to survive the merge that makes the work permanent ---


def _squash_repo(tmp_path: Path):
    """A repo where two commits were squashed into one, GitHub-style.

    The squash commit's body carries each original subject as a ``* `` bullet, which is
    what makes the mapping a RECORDED link rather than an inference.
    """
    import subprocess

    root = tmp_path / "squashrepo"
    root.mkdir()

    def run(*a, **kw):
        return subprocess.run(
            list(a),
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            **kw,
        )

    run("git", "init", "-q")
    run("git", "config", "user.email", "t@example.com")
    run("git", "config", "user.name", "T")
    (root / "base.txt").write_text("base", encoding="utf-8")
    run("git", "add", "-A")
    run("git", "commit", "-q", "-m", "base")

    # Two commits that will be squashed away.
    originals = []
    for subject in ("feat: the first thing", "fix: the second thing"):
        (root / f"{subject[:8].strip()}.txt").write_text(subject, encoding="utf-8")
        run("git", "add", "-A")
        run("git", "commit", "-q", "-m", subject)
        originals.append(run("git", "rev-parse", "HEAD").stdout.strip())

    # Rewind and land them as ONE commit, the way a squash merge does.
    run("git", "reset", "-q", "--hard", "HEAD~2")
    (root / "squashed.txt").write_text("both", encoding="utf-8")
    run("git", "add", "-A")
    body = "chore: land both (#42)\n\n* feat: the first thing\n\n* fix: the second thing\n"
    run("git", "commit", "-q", "-m", body)
    squash = run("git", "rev-parse", "HEAD").stdout.strip()
    return root, originals, squash


def test_ownership_survives_a_squash_merge(db, tmp_path):
    """THE LIMIT THIS FIXES, found while cleaning up after the attribution work shipped.

    record_commit_ownership records BRANCH shas, and this repo squash-merges every PR. So
    the moment a branch lands, the commits a work order claimed stop being ancestors of
    HEAD: `git merge-base --is-ancestor 4a5221cf main` returns non-zero because #687
    squashed 18 commits into 14b8693c. Attribution was therefore correct for in-flight work
    and inert for merged work — half the value, and silently so.

    GitHub's squash writes each original subject into the merge body as a ``* `` bullet.
    That is a recorded link, so the mapping is read rather than guessed.
    """
    from core.work_orders.range_attribution import reachable_ownership, resolve_squashed

    root, originals, squash = _squash_repo(tmp_path)

    assert resolve_squashed(originals[0], repo_root=root) == squash
    reachable, squashed_into, lost = reachable_ownership(originals, repo_root=root)

    assert reachable == [], "the originals should not be reachable after a squash"
    assert set(squashed_into.values()) == {squash}
    assert lost == [], f"a mappable commit was reported lost: {lost}"


def test_a_neighbours_claim_still_applies_after_their_branch_merges(db, tmp_path):
    """The consequence that actually matters. Exclusion reads another work order's recorded
    ownership; if their shas stop resolving the moment they merge, their claim evaporates
    and the range reads as having no neighbours — indistinguishable from a range that
    genuinely has none."""
    import json as _json

    from core.work_orders.artifacts import set_wo_artifact
    from core.work_orders.range_attribution import (
        OWNERSHIP_KEY,
        OWNERSHIP_KIND,
        attribute_range,
    )

    root, originals, squash = _squash_repo(tmp_path)
    set_wo_artifact(
        "wo-neighbour",
        OWNERSHIP_KIND,
        _json.dumps({"commits": originals}),
        instance_key=OWNERSHIP_KEY,
        db_path=db,
    )

    result = attribute_range("wo-mine", f"{squash}~1..{squash}", repo_root=root, db_path=db)

    assert squash in result.excluded, (
        "the neighbour's claim did not follow their commits through the squash, so their "
        "work would be graded against this work order"
    )
    assert result.excluded[squash] == "wo-neighbour"


def test_unreachable_owned_commits_are_reported(db, tmp_path):
    """A squash that cannot be followed is NOT the same as having no neighbours, and the
    two rendered identically before this. Silent degradation to 'not narrowed' is the
    absent-is-not-clean shape again: nothing looked wrong, and the reason was that nothing
    could be seen."""
    import json as _json

    from core.work_orders.artifacts import set_wo_artifact
    from core.work_orders.range_attribution import (
        OWNERSHIP_KEY,
        OWNERSHIP_KIND,
        attribute_range,
    )

    root, originals, squash = _squash_repo(tmp_path)
    # A recorded sha that never existed here: unreachable AND unmappable.
    set_wo_artifact(
        "wo-mine",
        OWNERSHIP_KIND,
        _json.dumps({"commits": ["0" * 40]}),
        instance_key=OWNERSHIP_KEY,
        db_path=db,
    )

    result = attribute_range("wo-mine", f"{squash}~1..{squash}", repo_root=root, db_path=db)

    assert "no longer reachable" in result.note, result.note
    assert "could not be mapped" in result.note


def test_an_ambiguous_squash_is_not_resolved(db, tmp_path):
    """Two merge commits carrying the same subject bullet cannot both be the answer.
    Picking the first would be a guess wearing an answer's clothes, so it returns None and
    the commit is reported unmappable instead."""
    import subprocess

    from core.work_orders.range_attribution import resolve_squashed

    root, originals, _squash = _squash_repo(tmp_path)
    # A SECOND commit claiming the same original subject.
    (root / "again.txt").write_text("again", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(root), capture_output=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "chore: land both again (#43)\n\n* feat: the first thing\n"],
        cwd=str(root),
        capture_output=True,
    )

    assert resolve_squashed(originals[0], repo_root=root) is None


def test_an_unmappable_neighbour_claim_is_reported_too(db, tmp_path):
    """AN INDEPENDENT REVIEW CAUGHT THIS ASYMMETRY IN THE SAME DIFF THAT INTRODUCED IT.

    reachable_ownership names unreachable-and-unmappable commits for THIS work order's own
    side. _squash_aware_index dropped a NEIGHBOUR's on the floor, and attribute_range then
    reported "none of the N commits is recorded as belonging to another work order" — an
    absence it had not established.

    Candid on one side and silent on the other is worse than either, because the silence
    is invisible next to the candour: a reader who sees one caveat reasonably assumes the
    other case would also have been named.
    """
    import json as _json

    from core.work_orders.artifacts import set_wo_artifact
    from core.work_orders.range_attribution import (
        OWNERSHIP_KEY,
        OWNERSHIP_KIND,
        attribute_range,
    )

    root, shas = _repo(tmp_path)
    # A neighbour claiming a commit that never existed in this repo: unreachable AND
    # unmappable, so its claim cannot be applied to the range.
    set_wo_artifact(
        "wo-neighbour",
        OWNERSHIP_KIND,
        _json.dumps({"commits": ["f" * 40]}),
        instance_key=OWNERSHIP_KEY,
        db_path=db,
    )

    result = attribute_range("wo-mine", f"{shas[0]}..{shas[5]}", repo_root=root, db_path=db)

    assert "recorded by OTHER work orders" in result.note, result.note
    assert (
        "may be graded here" in result.note
    ), "the range was reported as having no neighbour claims when one could not be located"


def test_a_gate_blocked_close_still_reports_bookkeeping_that_did_not_land(
    db, tmp_path, monkeypatch
):
    """THE PATH THAT ACTUALLY HAPPENS, and the one the first test could not reach.

    `_bookkeeping_errors` was merged into the success result ~400 lines below where it is
    populated, and five returns sit in between -- including `if gate_failures and not
    force`, which is the NORMAL blocked-close outcome. So an unpinned boundary or
    unrecorded ownership reached the operator only on a close that had already succeeded.

    The test above passes `force=True` "to get past the gates", which is precisely the one
    path that already worked -- so it confirmed the behaviour while the common case stayed
    silent. This one takes the gate failure instead (WO b302834b task cb64fa0a).
    """
    from core.work_orders.close import close_work_order

    def _explode(*_a, **_kw):
        raise RuntimeError("authority unwritable")

    monkeypatch.setattr("core.work_orders.delivery_boundary.record_delivery_boundary_end", _explode)
    monkeypatch.setattr("core.work_orders.range_attribution.record_commit_ownership", _explode)

    repo, _ = _git_repo(tmp_path / "repo")
    wid = _wo_with_boundary(db, repo, "core/")
    # close accepts only pushed/ci_issues; this test needs a GATE refusal (verdict,
    # affirmation), not a phase refusal, so the WO must first be past the phase check --
    # `_wo_with_boundary` seeds `in_progress`.
    import sqlite3

    _conn = sqlite3.connect(str(db))
    _conn.execute(
        "UPDATE business_work_orders SET status = 'pushed' WHERE work_order_id = ?", (wid,)
    )
    _conn.commit()
    _conn.close()
    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))

    # NO force: a hermetic work order has no verdict and no affirmation, so the gates
    # refuse -- which is the return that was dropping the bookkeeping.
    result = close_work_order(
        work_order_id=wid, source_root=tmp_path, dream_studio_home=tmp_path, skip_verify=True
    )

    assert result.get("ok") is False, "expected the gates to refuse; this test needs that path"
    assert result.get("failures"), result
    assert (
        "delivery_boundary_error" in result
    ), f"a blocked close discarded the boundary failure: {sorted(result)}"
    assert "commit_ownership_error" in result, sorted(result)


def test_a_neighbour_that_landed_elsewhere_is_not_reported_as_unmappable(db, tmp_path):
    """ABSENCE IS NOT CLEAN, BUT PRESENCE IS NOT ALWAYS DIRTY EITHER.

    `_squash_aware_index` put two different facts in one bucket: a neighbour sha it could
    not map at all, and one it FOLLOWED to a squash commit that turned out to be outside
    this range. The second is accounted for -- the commit was located and it is not here --
    but it fired the same caveat, "a neighbour's work may be graded here".

    Measured on this branch: 11 long-merged commits that could not possibly appear in a
    17-commit range, so the caveat was on for every verify. An alarm that is always on is
    one a grader learns to skip, which costs the honest signal it was added for
    (WO `b302834b` task `127adf0a`).

    The unmappable case must still be reported, or the fix trades a false alarm for
    silence -- so both halves are asserted here.
    """
    from core.work_orders.range_attribution import _squash_aware_index

    root, shas = _repo(tmp_path)
    in_range = {shas[-1]}

    # A sha that is not reachable and cannot be resolved: genuinely unknown.
    unknown = "0" * 40
    _extended, unmappable = _squash_aware_index({unknown: "wo-neighbour"}, in_range, root)
    assert unmappable == [unknown], (
        "an unresolvable neighbour sha must still be reported; silence here would trade a "
        "false alarm for the absence-is-not-clean defect"
    )

    # A sha that IS reachable is in the history and needs no caveat at all.
    _extended2, unmappable2 = _squash_aware_index({shas[0]: "wo-neighbour"}, in_range, root)
    assert unmappable2 == [], f"a reachable neighbour sha was reported as unmappable: {unmappable2}"

    # THE BRANCH THE FIX ACTUALLY CHANGED, which the two assertions above do not reach:
    # a sha that is unreachable but DOES resolve, to a commit outside the range. The first
    # version of this test exercised only `target is None` and the reachable-continue, so
    # it passed against the pre-fix code -- a re-review ran both implementations on this
    # fixture and got the same answer from each.
    #
    # `resolve_squashed` is patched rather than fabricating a squash merge, because what is
    # under test is what `_squash_aware_index` DOES with a resolved-but-out-of-range
    # target, not whether git can be made to produce one (the squash-merge path has its own
    # tests below).
    from unittest.mock import patch as _patch

    outside = shas[0]  # reachable, and deliberately NOT in in_range
    with (
        _patch("core.work_orders.range_attribution.resolve_squashed", return_value=outside),
        _patch("core.work_orders.range_attribution._is_reachable", return_value=False),
    ):
        extended3, unmappable3 = _squash_aware_index({unknown: "wo-neighbour"}, in_range, root)
    assert unmappable3 == [], (
        "a neighbour sha that was FOLLOWED to a commit outside this range is accounted "
        "for, not unknown -- reporting it fires the caveat on every verify, and an alarm "
        f"that is always on is one a grader learns to skip. Got: {unmappable3}"
    )
    assert (
        outside not in extended3
    ), "a target outside the range must not be added to the ownership index either"


#: The range's oldest commit is c1 (the range is `c0..c3`), so this is the floor
#: `_partition_by_range_floor` compares a neighbour commit against.
_FLOOR = datetime(2025, 6, 2, 12, 0, 0, tzinfo=timezone.utc)
_FLOOR_EPOCH = int(_FLOOR.timestamp())
_DEFAULT_RANGE_DATES = [
    "2025-06-01T12:00:00+00:00",  # c0, excluded from `c0..c3`
    "2025-06-02T12:00:00+00:00",  # c1, the floor
    "2025-06-03T12:00:00+00:00",  # c2
    "2025-06-04T12:00:00+00:00",  # c3, the newest in range
]


def _iso(epoch: int, hours_east: int = 0) -> str:
    """An instant as an ISO-8601 string in a fixed UTC offset, so a wall-clock reading of it
    differs from its epoch value whenever the offset is not zero."""
    zone = timezone(timedelta(hours=hours_east))
    return datetime.fromtimestamp(epoch, zone).isoformat()


def _dated_repo(
    tmp_path: Path,
    sides: dict[str, tuple[str, str]] | None = None,
    range_dates: list[str] | None = None,
):
    """A repo whose every timestamp is fixed, plus commits that no branch reaches.

    Returns ``(root, range_expr, side_shas)``. The range is ``c0..c3``, so its oldest commit
    is c1. ``sides`` maps a name to ``(author_date, committer_date)``; each is committed on a
    detached HEAD that is then abandoned. The objects stay readable (so a timestamp can be
    read) while no commit on HEAD descends from them and no squash commit names their subject
    (so they are neither reachable nor mappable).

    Every date is passed explicitly. The test this replaced read ``origin/main...HEAD`` of the
    checkout and the operator's live authority, so what it saw depended on which commits
    happened to sit above main on the machine running it.
    """
    root = tmp_path / "dated-repo"
    root.mkdir()
    base_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }

    def git(*args: str, authored: str | None = None, committed: str | None = None) -> str:
        env = dict(base_env)
        if authored:
            env["GIT_AUTHOR_DATE"] = authored
        if committed:
            env["GIT_COMMITTER_DATE"] = committed
        out = subprocess.run(
            ["git", "-c", "commit.gpgsign=false", *args],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=30,
        )
        assert out.returncode == 0, f"git {args}: {out.stderr}"
        return out.stdout.strip()

    def commit(name: str, authored: str, committed: str) -> str:
        (root / f"{name}.txt").write_text(name, encoding="utf-8")
        git("add", "-A")
        git("commit", "-q", "-m", f"commit {name}", authored=authored, committed=committed)
        return git("rev-parse", "HEAD")

    git("init", "-q")
    dates = range_dates or _DEFAULT_RANGE_DATES
    shas = [commit(f"c{i}", when, when) for i, when in enumerate(dates)]
    tip = git("rev-parse", "HEAD")

    side_shas: dict[str, str] = {}
    for name, (authored, committed) in (sides or {}).items():
        git("checkout", "-q", "--detach", shas[0])
        side_shas[name] = commit(f"side-{name}", authored, committed)
    git("checkout", "-q", "--detach", tip)

    # The fixture's premise, asserted rather than assumed: a side commit that turned out to
    # be reachable would make every test built on it vacuous.
    from core.work_orders.range_attribution import _is_reachable

    for name, sha in side_shas.items():
        assert not _is_reachable(sha, root), f"side commit {name} is reachable"
    return root, f"{shas[0]}..{shas[3]}", side_shas


def _dated_repo_with_side_commits(tmp_path: Path):
    """The two extremes: ``(root, range_expr, old_side_sha, new_side_sha)``, dated 2020 and
    2030 against a range dated mid-2025."""
    old, new = "2020-01-01T12:00:00+00:00", "2030-01-01T12:00:00+00:00"
    root, expr, side = _dated_repo(tmp_path, {"old": (old, old), "new": (new, new)})
    return root, expr, side["old"], side["new"]


def test_a_neighbour_commit_that_predates_the_range_is_not_a_standing_caveat(db, tmp_path):
    """The end-to-end property of `attribute_range`, on a fixture with fixed dates.

    A neighbour recorded a commit that is unreachable and unmappable, but it was committed
    BEFORE the range's oldest commit, so it cannot have been squashed into the range. That
    is arithmetic, not evidence, and it must not raise "a neighbour's work may be graded
    here": measured on the live repository, every unmappable commit predated the range, so
    the caveat fired on every verify and an alarm that is always on is one a grader skips.

    This replaces a test that ran `attribute_range` against the operator's real
    `~/.dream-studio` authority and `origin/main...HEAD`. It passed on a clean checkout only
    because an empty range returns before the caveat is computed -- so it asserted nothing
    until a commit sat above main, and then asserted whatever the machine's authority held
    (236 unresolvable neighbour commits on the one it was reported from; GitHub issue #904).
    """
    from core.work_orders.range_attribution import attribute_range

    root, expr, old_side, _new_side = _dated_repo_with_side_commits(tmp_path)
    _own(db, "wo-neighbour", [old_side])

    result = attribute_range("wo-mine", expr, repo_root=root, db_path=db)

    assert "may be graded here" not in result.note, (
        "the neighbour caveat fired for a commit that predates the range's oldest commit "
        f"and so cannot be inside it: {result.note}"
    )
    assert "predate this range's oldest commit" in result.note, (
        "the commit was ruled out by its date, and the note must say so -- silence here "
        f"would be the absence-is-not-clean defect again: {result.note}"
    )


def test_a_neighbour_commit_that_could_be_in_the_range_still_raises_the_caveat(db, tmp_path):
    """The control for the test above, without which it passes against a caveat that is
    never raised -- the always-quiet counterpart of the always-on alarm.

    The same unreachable-and-unmappable neighbour commit, dated AFTER the range's oldest
    commit: nothing rules out that its content sits in the range under a message that does
    not name it, so the caveat must fire.
    """
    from core.work_orders.range_attribution import attribute_range

    root, expr, _old_side, new_side = _dated_repo_with_side_commits(tmp_path)
    _own(db, "wo-neighbour", [new_side])

    result = attribute_range("wo-mine", expr, repo_root=root, db_path=db)

    assert "may be graded here" in result.note, (
        "an unmappable neighbour commit that does not predate the range was reported as "
        f"harmless: {result.note}"
    )
    assert "predate this range's oldest commit" not in result.note, result.note


# THE EDGES OF THE FLOOR. The two extremes above (2020, 2030) are satisfied by many wrong
# implementations -- a floor taken from the newest range commit instead of the oldest, a
# `<=` for a `<`, an author date for a committer date -- because none of them is within a
# day of the answer. These cases sit on and around the floor, as instants.
#
# Each is `(author_date, committer_date, ruled_out)`. A neighbour commit is ruled out only
# when it is strictly OLDER than the range's oldest commit, because only then can it not have
# been squashed into the range; at the floor or after it, nothing excludes it.
_FLOOR_EDGE_CASES = {
    "exactly_at_the_floor": (_iso(_FLOOR_EPOCH), _iso(_FLOOR_EPOCH), False),
    "one_second_before_the_floor": (_iso(_FLOOR_EPOCH - 1), _iso(_FLOOR_EPOCH - 1), True),
    "one_second_after_the_floor": (_iso(_FLOOR_EPOCH + 1), _iso(_FLOOR_EPOCH + 1), False),
    # Between c1 (the floor) and c2: inside the span of the range, so it could be anywhere.
    "mid_range": (_iso(_FLOOR_EPOCH + 6 * 3600), _iso(_FLOOR_EPOCH + 6 * 3600), False),
    # One hour after c3, the newest commit in range.
    "after_the_newest_range_commit": (
        _iso(_FLOOR_EPOCH + 2 * 86400 + 3600),
        _iso(_FLOOR_EPOCH + 2 * 86400 + 3600),
        False,
    ),
    # Instants, not wall-clock strings. The same instant as the floor written in two other
    # offsets reads as 17:00 and 02:00 the next day.
    "the_floor_instant_written_in_plus_5": (_iso(_FLOOR_EPOCH, 5), _iso(_FLOOR_EPOCH, 5), False),
    "the_floor_instant_written_in_plus_14": (
        _iso(_FLOOR_EPOCH, 14),
        _iso(_FLOOR_EPOCH, 14),
        False,
    ),
    # 12:00 on the floor's day in +14:00 is the evening BEFORE it in UTC: the same wall-clock
    # reading as the floor, an earlier instant, so it is ruled out.
    "floor_wall_clock_in_plus_14_is_an_earlier_instant": (
        "2025-06-02T12:00:00+14:00",
        "2025-06-02T12:00:00+14:00",
        True,
    ),
    # And the other way round: 12:00 in -05:00 is 17:00 UTC, a later instant.
    "floor_wall_clock_in_minus_5_is_a_later_instant": (
        "2025-06-02T12:00:00-05:00",
        "2025-06-02T12:00:00-05:00",
        False,
    ),
    # THE COMMITTER DATE IS THE ONE USED (`git show --format=%ct`, documented on
    # `_commit_timestamp`). A commit authored long ago and committed after the floor -- a
    # rebased or cherry-picked commit -- is not provably older than the range.
    "authored_long_ago_but_committed_after_the_floor": (
        _iso(_FLOOR_EPOCH - 10 * 86400),
        _iso(_FLOOR_EPOCH + 1),
        False,
    ),
    "authored_after_the_floor_but_committed_before_it": (
        _iso(_FLOOR_EPOCH + 10 * 86400),
        _iso(_FLOOR_EPOCH - 1),
        True,
    ),
}


@pytest.mark.parametrize("case", sorted(_FLOOR_EDGE_CASES))
def test_a_neighbour_commit_is_ruled_out_only_when_strictly_older_than_the_floor(
    db, tmp_path, case
):
    from core.work_orders.range_attribution import attribute_range

    authored, committed, ruled_out = _FLOOR_EDGE_CASES[case]
    root, expr, side = _dated_repo(tmp_path, {"edge": (authored, committed)})
    _own(db, "wo-neighbour", [side["edge"]])

    note = attribute_range("wo-mine", expr, repo_root=root, db_path=db).note

    if ruled_out:
        assert "may be graded here" not in note, f"{case}: should be ruled out by date: {note}"
        assert "predate this range's oldest commit" in note, f"{case}: {note}"
    else:
        assert "may be graded here" in note, f"{case}: could be in the range, so: {note}"
        assert "predate this range's oldest commit" not in note, f"{case}: {note}"


def test_a_neighbour_commit_with_no_readable_timestamp_still_raises_the_caveat(db, tmp_path):
    """Unknown is not safe: this is the live failure mode behind #904.

    A neighbour recorded a sha this repository has never seen, so its date cannot be read
    and nothing rules it out. It is also pinned, from the other side and with a different
    fixture, by `test_an_unmappable_neighbour_claim_is_reported_too`.
    """
    from core.work_orders.range_attribution import attribute_range

    root, expr, _side = _dated_repo(tmp_path)
    _own(db, "wo-neighbour", ["f" * 40])

    note = attribute_range("wo-mine", expr, repo_root=root, db_path=db).note

    assert "may be graded here" in note, note
    assert "predate this range's oldest commit" not in note, note


def test_a_range_with_no_readable_timestamp_rules_nothing_out(db, tmp_path):
    """If the range's own dates cannot be read there is no floor to compare against, and a
    neighbour commit dated 2020 must not be called harmless on the strength of nothing.

    A zero timestamp is how an unreadable one is told apart here (`if t` drops both None and
    0), so every commit in the range is written at the epoch.
    """
    from core.work_orders.range_attribution import attribute_range

    epoch = "1970-01-01T00:00:00+00:00"
    old = "2020-01-01T12:00:00+00:00"
    root, expr, side = _dated_repo(tmp_path, {"old": (old, old)}, range_dates=[epoch] * 4)
    _own(db, "wo-neighbour", [side["old"]])

    note = attribute_range("wo-mine", expr, repo_root=root, db_path=db).note

    assert "may be graded here" in note, note
    assert "predate this range's oldest commit" not in note, note


def test_one_zero_timestamp_in_the_range_does_not_become_the_floor(db, tmp_path):
    """A single commit dated at the epoch (a bad import, a clock that was never set) must
    not be read as the range's oldest, or nothing would ever be ruled out again.

    `_partition_by_range_floor` drops falsy timestamps before taking the minimum, so the
    floor here is c2's date and the 2020 neighbour commit predates it.
    """
    from core.work_orders.range_attribution import attribute_range

    dates = list(_DEFAULT_RANGE_DATES)
    dates[1] = "1970-01-01T00:00:00+00:00"
    old = "2020-01-01T12:00:00+00:00"
    root, expr, side = _dated_repo(tmp_path, {"old": (old, old)}, range_dates=dates)
    _own(db, "wo-neighbour", [side["old"]])

    note = attribute_range("wo-mine", expr, repo_root=root, db_path=db).note

    assert "may be graded here" not in note, note
    assert "predate this range's oldest commit" in note, note


# ── WO 654a54d7: a pin means finished, and only close means finished ───────────


def _seed_work_order(db_path: Path, wo_id: str, status: str) -> None:
    """A row the boundary code can read a status from."""
    import sqlite3

    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT OR REPLACE INTO business_work_orders"
        " (work_order_id, project_id, title, status, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (wo_id, str(uuid.uuid4()), "t", status, "2026-09-11T00:00:00+00:00"),
    )
    conn.commit()
    conn.close()


def test_an_in_progress_work_order_is_never_graded_on_a_pinned_range(db, tmp_path):
    """The trap this work order exists for, held shut.

    `record_delivery_boundary_end` fires when the LAST TASK is marked done, and every
    task done is not closed -- a failing verdict sends the work order back to work. With
    the pin treated as authoritative, every remediation commit lands outside the graded
    range, so re-verification re-reports findings the fix already closed. Measured on
    WO 20796691 across three runs: the same two findings, both provably false at HEAD,
    while the range ended four commits behind it.

    A pinned end on a work order that is not closed is the state that must be unreachable.
    """
    from core.work_orders.delivery_boundary import record_delivery_boundary_end

    repo, start = _git_repo(tmp_path / "repo")
    wo_id = str(uuid.uuid4())
    _seed_work_order(db, wo_id, "in_progress")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    record_delivery_boundary_end(wo_id, repo_root=repo, db_path=db)

    # The pin IS recorded -- this is not about refusing to stamp it.
    assert read_delivery_boundary(wo_id, db_path=db)["end_commit"] == start

    expr, reason = boundary_commit_range(wo_id, db_path=db)
    assert expr == f"{start}..HEAD", (
        "an open work order was graded on its pinned range, so any commit made after the "
        "pin -- which is where remediation lives -- is invisible to its own re-review"
    )
    assert (
        reason and "not closed" in reason
    ), "the widening must be explained, or a reader cannot tell it from a missing pin"


def test_a_closed_work_order_keeps_its_pinned_range(db, tmp_path):
    """The other direction, without which the fix is just 'ignore the pin'.

    A closed work order's pin is the whole reason ends are stamped: an open range absorbs
    every later commit, which is how one boundary came to hold 217,524 chars of three
    other work orders' changes.
    """
    from core.work_orders.delivery_boundary import record_delivery_boundary_end

    repo, start = _git_repo(tmp_path / "repo")
    wo_id = str(uuid.uuid4())
    _seed_work_order(db, wo_id, "closed")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    record_delivery_boundary_end(wo_id, repo_root=repo, db_path=db)

    expr, reason = boundary_commit_range(wo_id, db_path=db)
    assert expr == f"{start}..{start}", "a closed work order must keep its pin"
    assert reason is None


def test_an_unreadable_status_keeps_the_pin(db, tmp_path):
    """Which way this fails, decided against a measurement rather than by instinct.

    The first cut of this fix widened whenever the status could not be read. That
    re-opened the defect `test_a_finished_boundary_does_not_range_to_head` exists for:
    an open range on work order 3e6cf265 assembled 217,524 chars of three other work
    orders' changes and timed the grader out at 360s twice -- and that test duly went red,
    which is how the direction got corrected.

    A stamped end is positive evidence the work finished. A missing status row is not
    evidence it did not. So only an authority that explicitly reports a non-closed status
    widens the range; silence leaves the pin alone.
    """
    from core.work_orders.delivery_boundary import record_delivery_boundary_end

    repo, start_sha = _git_repo(tmp_path / "repo")
    wo_id = str(uuid.uuid4())
    # No business_work_orders row at all: unreadable, which is not "reopened".
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    end_sha = record_delivery_boundary_end(wo_id, repo_root=repo, db_path=db)["end_commit"]
    _second_commit(repo)

    expr, why = boundary_commit_range(wo_id, db_path=db)

    assert expr == f"{start_sha}..{end_sha}", (
        "an unreadable status widened the range, which is the 217,524-char grader timeout "
        "this repo already measured once"
    )
    assert why is None


def test_the_verdict_says_when_its_range_stops_short_of_head(db, tmp_path):
    """The number that would have turned three wasted runs into one.

    A grader noticed in prose that later commits sat outside the graded range. Nothing
    computed it, and the verdict recorded only `evidence_layer` -- so a failed verdict
    whose range excluded the fix was indistinguishable from a failed verdict about the fix.
    """
    from core.work_orders.verify_main import _describe_graded_range

    repo, first = _git_repo(tmp_path / "repo")
    wo_id = str(uuid.uuid4())
    _seed_work_order(db, wo_id, "closed")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)

    from core.work_orders.delivery_boundary import record_delivery_boundary_end

    record_delivery_boundary_end(wo_id, repo_root=repo, db_path=db)

    # Land two commits AFTER the pin, the way remediation does.
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    for n in (1, 2):
        (repo / f"later{n}.txt").write_text("x", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=repo, env=env, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", f"later {n}"],
            cwd=repo,
            env=env,
            check=True,
            capture_output=True,
        )

    described = _describe_graded_range(wo_id, repo_root=repo, db_path=db)

    assert described["range"] == f"{first}..{first}"
    assert described["commits_behind_head"] == 2, described
    assert described["stops_short_of_head"] is True
    assert "may already be fixed" in described["warning"], (
        "the number must come with the reading it needs, or it goes unnoticed the way it "
        "did for three runs"
    )


def test_a_range_that_reaches_head_says_so_without_a_warning(db, tmp_path):
    """No false alarm on the ordinary case, or the warning stops being read."""
    from core.work_orders.verify_main import _describe_graded_range

    repo, _ = _git_repo(tmp_path / "repo")
    wo_id = str(uuid.uuid4())
    _seed_work_order(db, wo_id, "in_progress")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)

    described = _describe_graded_range(wo_id, repo_root=repo, db_path=db)

    assert described["commits_behind_head"] == 0
    assert described["stops_short_of_head"] is False
    assert "warning" not in described


def test_every_terminal_status_keeps_its_pin_not_just_closed(db, tmp_path):
    """Closed is not the only way for a work order to finish.

    `_work_order_is_reopened` asked `status != "closed"`, so a CANCELLED or DELETED work
    order read as reopened and had its pinned range widened to HEAD -- handing a grader
    every later commit for work that had been abandoned. Found by the independent review
    of this work order's own fix, inside the letter of the task and reported anyway.

    Driven across the whole declared terminal set rather than the two that were wrong, so
    a status added to TERMINAL_WORK_ORDER_STATUSES tomorrow is covered without editing
    this test.
    """
    from core.work_orders.delivery_boundary import record_delivery_boundary_end
    from core.work_orders.task_status import TERMINAL_WORK_ORDER_STATUSES

    assert len(TERMINAL_WORK_ORDER_STATUSES) >= 3, TERMINAL_WORK_ORDER_STATUSES

    for status in TERMINAL_WORK_ORDER_STATUSES:
        repo, start = _git_repo(tmp_path / f"repo-{status}")
        wo_id = str(uuid.uuid4())
        _seed_work_order(db, wo_id, status)
        record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
        record_delivery_boundary_end(wo_id, repo_root=repo, db_path=db)
        _second_commit(repo)

        expr, why = boundary_commit_range(wo_id, db_path=db)

        assert expr == f"{start}..{start}", (
            f"a {status!r} work order had its pinned range widened to HEAD. That work is "
            "finished, so the grader would be handed every commit made after it ended"
        )
        assert why is None, f"a {status!r} pin carries no widening caveat: {why!r}"


def test_a_non_terminal_status_still_widens(db, tmp_path):
    """The other direction, without which the fix is just 'always keep the pin'.

    An in-progress or blocked work order can still acquire remediation commits after its
    end was stamped, which is the whole defect this work order exists for.
    """
    from core.work_orders.delivery_boundary import record_delivery_boundary_end
    from core.work_orders.task_status import (
        CANONICAL_WORK_ORDER_STATUSES,
        TERMINAL_WORK_ORDER_STATUSES,
    )

    open_statuses = [
        s for s in CANONICAL_WORK_ORDER_STATUSES if s not in TERMINAL_WORK_ORDER_STATUSES
    ]
    assert open_statuses, "every declared status is terminal, which cannot be right"

    for status in open_statuses:
        repo, start = _git_repo(tmp_path / f"open-{status}")
        wo_id = str(uuid.uuid4())
        _seed_work_order(db, wo_id, status)
        record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
        record_delivery_boundary_end(wo_id, repo_root=repo, db_path=db)

        expr, why = boundary_commit_range(wo_id, db_path=db)

        assert expr == f"{start}..HEAD", (
            f"a {status!r} work order kept its pin, so remediation landing after the stamp "
            "is invisible to its own re-verification"
        )
        assert why and "not closed" in why


def test_the_range_report_names_what_it_describes(db, tmp_path):
    """A range report that does not say which range it is invites the wrong reading.

    _describe_graded_range re-derives the range from the recorded delivery boundary. It
    does NOT report the commit set choose_locator actually graded, and the two diverge
    when the locator falls back to message-grep or to authority evidence -- where this
    then describes a boundary nobody graded. WO 654a54d7's own review named it as worth
    knowing rather than as a defect, which is exactly the kind of thing that becomes a
    defect once someone reads the field as authoritative.
    """
    from core.work_orders.verify_main import _describe_graded_range

    repo, _ = _git_repo(tmp_path / "named")
    wo_id = str(uuid.uuid4())
    _seed_work_order(db, wo_id, "in_progress")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)

    described = _describe_graded_range(wo_id, repo_root=repo, db_path=db)

    assert described["describes"] == "recorded_delivery_boundary", (
        "the range report does not say which range it is, so a reader cannot tell it "
        "from the commit set that was actually graded"
    )


def test_the_range_report_says_whether_it_is_what_was_graded(db, tmp_path):
    """Naming the range is not the same as saying it was the one read.

    The first fix for this added a  key -- true, and still leaving a reader to
    work out whether it matched the commit set the locator chose. WO 654a54d7's review
    refused that as disclosure standing in for the comparison the task asked for.

    Both directions, because a field that is always True and a field that is always False
    are equally useless.
    """
    from core.work_orders.verify_main import _describe_graded_range

    repo, _ = _git_repo(tmp_path / "graded")
    wo_id = str(uuid.uuid4())
    _seed_work_order(db, wo_id, "in_progress")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)

    matched = _describe_graded_range(
        wo_id, repo_root=repo, db_path=db, evidence_layer="recorded_delivery_boundary"
    )
    assert matched["range_is_what_was_graded"] is True
    # ONE spelling, shared with the no-range path: `undetermined`. An earlier version of
    # this fix answered under `not_graded_reason` while the no-range path used
    # `undetermined`, which is two vocabularies for one question.
    assert "undetermined" not in matched

    diverged = _describe_graded_range(
        wo_id, repo_root=repo, db_path=db, evidence_layer="authority_executable_checks"
    )
    assert diverged["range_is_what_was_graded"] is False, (
        "the report claims the boundary range was graded while the locator used "
        "authority evidence, so its HEAD-distance numbers describe a range nobody read"
    )
    assert "authority_executable_checks" in diverged["undetermined"]


def test_the_graded_range_reports_the_commit_set_that_was_actually_graded(db, tmp_path):
    """No distance is measured from a range nobody read, for any layer the system produces.

    A flag saying "this is not the graded set" printed BESIDE a commits_behind_head and a
    "may already be fixed" warning measured from that same unread range still puts a
    meaningless number in front of a reader. WO 654a54d7's review refused the flag twice.

    DRIVEN ACROSS THE DECLARED VOCABULARY, NOT AN INVENTED NAME. The first version of this
    test exercised its fallback arm with 'commit_message_grep', a layer string
    `choose_locator` cannot return -- so the branch it claimed to cover was never reached,
    while the real grep layer 'commit_search_union' went untested. The production code had
    the mirror-image bug: it listed 'boundary_working_tree' among the layers on which the
    boundary range IS the graded set, and that name appears nowhere else in the repository.
    Two independently invented vocabularies, neither checked against the one that exists.
    """
    from core.work_orders.verify_git import EVIDENCE_LAYERS
    from core.work_orders.verify_main import _describe_graded_range

    repo, _ = _git_repo(tmp_path / "withheld")
    wo_id = str(uuid.uuid4())
    _seed_work_order(db, wo_id, "in_progress")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    _second_commit(repo)

    declared = [name for name, _ in EVIDENCE_LAYERS]
    assert "recorded_delivery_boundary" in declared and "commit_search_union" in declared, declared

    graded = _describe_graded_range(
        wo_id, repo_root=repo, db_path=db, evidence_layer="recorded_delivery_boundary"
    )
    assert graded["range_is_what_was_graded"] is True
    assert isinstance(
        graded["commits_behind_head"], int
    ), "the ordinary path must still report the distance, or the fix is just silence"
    assert "undetermined" not in graded

    # EVERY other declared layer, so a new one cannot be added without a decision here.
    for layer in declared:
        if layer == "recorded_delivery_boundary":
            continue
        other = _describe_graded_range(wo_id, repo_root=repo, db_path=db, evidence_layer=layer)
        assert other["range_is_what_was_graded"] is False, layer
        assert other["commits_behind_head"] is None, (
            f"a HEAD distance was measured from a boundary range the {layer!r} locator did "
            "not grade, which is the number the task was filed against"
        )
        assert other["stops_short_of_head"] is None, layer
        assert (
            "warning" not in other
        ), f"the may-already-be-fixed warning was emitted for a range nobody read ({layer})"
        # ONE spelling for "no number here", shared with the no-range path.
        assert layer in other["undetermined"], (
            f"the withheld answer for {layer!r} is spelled under a different key than the "
            "no-range path uses, which is two vocabularies again"
        )


def test_every_undetermined_head_distance_answers_under_one_key(db, tmp_path, monkeypatch):
    """Two spellings of "why is there no number here" is one too many.

    Five paths through `_describe_graded_range` leave `stops_short_of_head` as None: no
    commit range, a locator that did not read the boundary, uncountable git output, and
    the two that raise. The first three answered under `undetermined` and the two raising
    ones under `unavailable` -- so a reader doing `described.get("undetermined")` got
    nothing back on the exception paths and a withheld distance read as a measured zero,
    which is the exact misreading the withholding exists to prevent.

    DRIVEN ON EVERY PATH, not on the two that changed. A test covering only the corrected
    paths would pass while a sixth path spelled a third key, and this function has already
    grown from two paths to five.
    """
    import core.work_orders.verify_main as vm
    from core.work_orders.verify_main import _describe_graded_range

    repo, _first = _git_repo(tmp_path / "repo")
    wo_id = str(uuid.uuid4())
    _seed_work_order(db, wo_id, "closed")

    described: list[tuple[str, dict]] = []

    # 1. NO RANGE: the work order has no recorded boundary at all.
    described.append(("no range", _describe_graded_range(wo_id, repo_root=repo, db_path=db)))

    # 2. THE LOCATOR DID NOT READ THE BOUNDARY. Any declared layer outside the boundary
    # set, taken from the production constant rather than typed.
    from core.work_orders.verify_git import EVIDENCE_LAYERS

    non_boundary = [
        n
        for n, _ in EVIDENCE_LAYERS
        if n not in {"recorded_delivery_boundary", "recorded_boundary_with_tree_context"}
    ]
    assert non_boundary, "no non-boundary layer is declared, so this case cannot be driven"
    assert non_boundary[0] == "commit_search_union", non_boundary

    # THE BOUNDARY IS PINNED BEFORE THIS CALL, and the ordering is the whole point. An
    # independent review traced the first version: this case ran while no boundary existed,
    # so it fell into the NO-RANGE branch and returned text byte-identical to case 1. Two
    # calls, one branch, and `len(withheld) == 5` counted calls -- so the test reported five
    # paths driven while the layer-naming branch was never reached here at all.
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)
    from core.work_orders.delivery_boundary import record_delivery_boundary_end

    record_delivery_boundary_end(wo_id, repo_root=repo, db_path=db)

    described.append(
        (
            "non-boundary layer",
            _describe_graded_range(
                wo_id, repo_root=repo, db_path=db, evidence_layer=non_boundary[0]
            ),
        )
    )

    # 3. THE BOUNDARY READ RAISES.
    def _boom(*a, **k):
        raise RuntimeError("boundary unreadable")

    # Patched at its SOURCE module: _describe_graded_range imports it inside the function
    # body, so the name never exists on verify_main to be replaced.
    import core.work_orders.delivery_boundary as db_mod

    monkeypatch.setattr(db_mod, "boundary_commit_range", _boom)
    described.append(("boundary raised", _describe_graded_range(wo_id, repo_root=repo, db_path=db)))
    monkeypatch.undo()

    # 4. GIT RAISES while being asked the distance, and 5. git answers uncountably. The
    # range was pinned above, before case 2.
    real_run = vm.subprocess.run

    def _raise_run(*a, **k):
        raise OSError("git missing")

    monkeypatch.setattr(vm.subprocess, "run", _raise_run)
    described.append(("git raised", _describe_graded_range(wo_id, repo_root=repo, db_path=db)))
    monkeypatch.undo()

    class _Uncountable:
        stdout = "not-a-number\n"

    def _uncountable_run(cmd, *a, **k):
        return _Uncountable() if "rev-list" in cmd else real_run(cmd, *a, **k)

    monkeypatch.setattr(vm.subprocess, "run", _uncountable_run)
    described.append(
        ("uncountable output", _describe_graded_range(wo_id, repo_root=repo, db_path=db))
    )
    monkeypatch.undo()

    withheld = [(name, d) for name, d in described if d.get("stops_short_of_head") is None]
    assert len(withheld) == 5, (
        "not every path withheld the distance, so this test is not exercising the five it "
        f"names: {[(n, d.get('stops_short_of_head')) for n, d in described]}"
    )

    # FIVE BRANCHES, NOT FIVE CALLS. The count alone passed while two calls collapsed onto
    # one branch and returned identical text; distinct reasons is what makes it five paths.
    reasons = {name: str(d.get("undetermined", "")) for name, d in withheld}
    assert len(set(reasons.values())) == 5, (
        "two of the five paths returned the SAME reason, so they are one branch wearing two "
        f"names and this test counts calls rather than paths: {reasons}"
    )

    for name, d in withheld:
        assert d.get("undetermined"), (
            f"the {name!r} path withheld the distance and gave no reason under "
            f"`undetermined`, so a reader checking that one key learns nothing: {d}"
        )
        assert str(d["undetermined"]).strip(), f"the {name!r} reason is empty: {d}"

    # AND NO SECOND SPELLING SURVIVES. The point is one key, not two that happen to agree.
    stragglers = {name: d for name, d in withheld if "unavailable" in d}
    assert not stragglers, (
        "a path still answers under `unavailable` beside `undetermined`, which is the two "
        f"-keys-for-one-question shape this fixed: {stragglers}"
    )


def test_the_withheld_state_is_driven_with_the_canonical_evidence_layers(db, tmp_path):
    """Every declared layer, from the production constant -- not a string someone typed.

    `_describe_graded_range` withholds the distance whenever the locator did not read the
    delivery boundary. A test naming one layer by hand proves the branch works for that
    spelling and says nothing about a layer added tomorrow; worse, two evidence-layer
    names were once INVENTED in this area and neither was producible, so a typed string is
    exactly the failure mode here.

    So the layers come from `verify_git.EVIDENCE_LAYERS`, and every declared layer outside
    `_describe_graded_range`'s own boundary set must withhold both numbers and say why.
    """
    from core.work_orders.verify_git import EVIDENCE_LAYERS
    from core.work_orders.verify_main import _describe_graded_range

    repo, _first = _git_repo(tmp_path / "repo")
    wo_id = str(uuid.uuid4())
    _seed_work_order(db, wo_id, "closed")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)

    from core.work_orders.delivery_boundary import record_delivery_boundary_end

    record_delivery_boundary_end(wo_id, repo_root=repo, db_path=db)

    declared = [name for name, _ in EVIDENCE_LAYERS]
    assert declared, "no evidence layer is declared, so this test would assert nothing"

    boundary = {"recorded_delivery_boundary", None}
    checked = 0
    for layer in declared:
        described = _describe_graded_range(wo_id, repo_root=repo, db_path=db, evidence_layer=layer)
        if layer in boundary:
            # The boundary layer is the one case that DOES measure; asserted so this test
            # cannot pass by withholding everywhere.
            assert described.get("range_is_what_was_graded") is True, described
            assert described.get("commits_behind_head") is not None, described
            continue
        checked += 1
        assert described["range_is_what_was_graded"] is False, described
        assert described["commits_behind_head"] is None, (
            f"layer {layer!r} produced a distance measured from a range the grader never "
            f"read, which is a number that means nothing: {described}"
        )
        assert described["stops_short_of_head"] is None, described
        assert layer in str(described.get("undetermined", "")), (
            f"the reason does not name the layer that caused it, so a reader cannot tell "
            f"which locator withheld the number: {described}"
        )

    assert checked >= 1, (
        f"no non-boundary layer was exercised; declared layers are {declared} and all of "
        "them are treated as boundary layers, so the withheld branch is untested"
    )


def test_a_disqualified_locator_survives_an_unreadable_boundary(db, tmp_path, monkeypatch):
    """The combination no earlier test reached, named by a second review round.

    The accumulator fix routed three branches through `_undetermined` and left the
    boundary-read exception returning a literal dict -- so a non-boundary locator meeting
    an unreadable boundary still lost the locator's reason, which is the exact overwrite
    the fix was filed against surviving in the one branch that skipped the accumulator.
    Neither existing test drove both conditions at once: one varied the layer with a
    readable boundary, the other broke the boundary with a boundary layer.

    The literal also dropped `describes`, `evidence_layer` and `range_is_what_was_graded`,
    so a reader could not tell WHICH locator had been used on the one path that most needed
    saying so.
    """
    import core.work_orders.delivery_boundary as db_mod
    from core.work_orders.verify_git import EVIDENCE_LAYERS
    from core.work_orders.verify_main import _describe_graded_range

    repo, _first = _git_repo(tmp_path / "repo")
    wo_id = str(uuid.uuid4())
    _seed_work_order(db, wo_id, "closed")

    non_boundary = [
        n
        for n, _ in EVIDENCE_LAYERS
        if n not in {"recorded_delivery_boundary", "recorded_boundary_with_tree_context"}
    ]
    assert non_boundary, "no non-boundary layer is declared, so this case cannot be driven"
    layer = non_boundary[0]
    assert layer == "commit_search_union", non_boundary

    def _boom(*a, **k):
        raise RuntimeError("boundary unreadable")

    monkeypatch.setattr(db_mod, "boundary_commit_range", _boom)
    described = _describe_graded_range(wo_id, repo_root=repo, db_path=db, evidence_layer=layer)

    reason = str(described.get("undetermined", ""))
    assert layer in reason, (
        "the locator's reason was discarded when the boundary read also failed, so a "
        f"reader is told the boundary was unreadable and never that the graded set was "
        f"not this range anyway: {described}"
    )
    assert (
        "could not be read" in reason
    ), f"the boundary failure itself went unreported: {described}"
    assert (
        reason.count(";") >= 1
    ), f"both causes applied and only one reason is recorded: {reason!r}"

    # The fields the literal dropped. A path that cannot say which locator ran is the one
    # where naming it matters most.
    assert described["evidence_layer"] == layer, described
    assert described["range_is_what_was_graded"] is False, described
    assert described["stops_short_of_head"] is None, described


def test_every_graded_range_answer_carries_the_same_shape(db, tmp_path, monkeypatch):
    """One shape from every exit, so a reader needs one set of keys.

    `_describe_graded_range` has exits that measure, exits that withhold, and exits that
    raise. The boundary-read exception used to return a fresh literal carrying three keys
    while every other path returned `out` carrying six, so a consumer reading
    `evidence_layer` or `range_is_what_was_graded` got None on the one path where knowing
    which locator ran matters most -- and `.get()` made that indistinguishable from a
    locator that had not been set.

    Driven across ALL THREE classes rather than asserted about the corrected one: a test
    covering only the exception path would pass while a fourth exit shipped its own shape,
    which is how this one arrived.
    """
    import core.work_orders.delivery_boundary as db_mod
    import core.work_orders.verify_main as vm
    from core.work_orders.verify_main import _describe_graded_range

    repo, _first = _git_repo(tmp_path / "repo")
    wo_id = str(uuid.uuid4())
    _seed_work_order(db, wo_id, "closed")
    record_delivery_boundary(wo_id, repo_root=repo, db_path=db)

    from core.work_orders.delivery_boundary import record_delivery_boundary_end

    record_delivery_boundary_end(wo_id, repo_root=repo, db_path=db)

    # 1. MEASURES -- the boundary layer against a readable range.
    measured = _describe_graded_range(wo_id, repo_root=repo, db_path=db)

    # 2. WITHHOLDS -- a declared layer that did not read the boundary.
    from core.work_orders.verify_git import EVIDENCE_LAYERS

    other = [n for n, _ in EVIDENCE_LAYERS if n != "recorded_delivery_boundary"][0]
    withheld = _describe_graded_range(wo_id, repo_root=repo, db_path=db, evidence_layer=other)

    # 3. RAISES -- the boundary read itself fails.
    def _boom(*a, **k):
        raise RuntimeError("boundary unreadable")

    monkeypatch.setattr(db_mod, "boundary_commit_range", _boom)
    raised = _describe_graded_range(wo_id, repo_root=repo, db_path=db)
    monkeypatch.undo()

    # THE KEYS A READER NEEDS ON EVERY ANSWER. Not the full key set -- `warning` and
    # `commits_behind_head` legitimately appear only where a distance was measured.
    required = {"describes", "evidence_layer", "range_is_what_was_graded", "stops_short_of_head"}
    for name, answer in (("measured", measured), ("withheld", withheld), ("raised", raised)):
        missing = required - set(answer)
        assert not missing, (
            f"the {name!r} exit omits {sorted(missing)}, so a consumer reading those keys "
            f"cannot tell an absent value from an unset one: {answer}"
        )

    # And the three are genuinely the three classes, or this asserts one shape three times.
    assert measured.get("commits_behind_head") is not None, measured
    assert withheld.get("commits_behind_head") is None, withheld
    assert withheld["evidence_layer"] == other, withheld
    assert "could not be read" in str(raised.get("undetermined", "")), raised
