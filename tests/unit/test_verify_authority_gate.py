"""WO-FIX-VERIFY-GATE: independent_review certifies from authority+diff, not
commit-message grep.

The verify gate greps git for the WO id/title. A squash merge never carries the
id into the merged commit, so grep-by-id finds nothing and every squash-merged
WO was forced to close with force=True (or a wo-<shortid> branch-pointer hack).
The fix: when _collect_git_commits finds nothing, fall back to the WO's own
executable AC results (SQL/TEST/API-CHECK) as objective authority proof — a
WO-scoped signal that does not depend on commit messages. Only genuinely-no-
evidence (no commits AND no passing executable check) stays unreviewable
(no false-done). When the `claude` grader CLI is absent (Popen raises
FileNotFoundError), that grader is treated as unreviewable rather than crashing
the whole verify — the post-merge main-red this WO's follow-up repaired.
"""

from __future__ import annotations

import sqlite3
import subprocess
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

from core.config.sqlite_bootstrap import bootstrap_database
from core.work_orders.verify import _authority_evidence
from tests.helpers.independent_runner import as_independent_verifier

NOW = "2026-01-01T00:00:00.000000Z"


def _make_git_repo(tmp_path: Path, messages: list[str]) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    env = dict(cwd=str(repo), capture_output=True, text=True, check=True)
    subprocess.run(["git", "init", "-q"], **env)
    subprocess.run(["git", "config", "user.email", "t@t"], **env)
    subprocess.run(["git", "config", "user.name", "t"], **env)
    for i, msg in enumerate(messages):
        (repo / f"f{i}.txt").write_text(msg, encoding="utf-8")
        subprocess.run(["git", "add", "-A"], **env)
        subprocess.run(["git", "commit", "-q", "-m", msg], **env)
    return repo


def _make_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "state" / "studio.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    bootstrap_database(db_path)
    return db_path


@contextmanager
def _patch_db(db_path: Path):
    fake = MagicMock()
    fake.sqlite_path = db_path
    with patch("interfaces.cli.ds.resolve_installed_runtime_paths", return_value=fake):
        yield


def _seed_wo(db_path: Path, *, work_order_id: str, title: str, ac: str | None) -> None:
    project_id = str(uuid.uuid4())
    milestone_id = str(uuid.uuid4())
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO business_projects (project_id, name, description, status, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?)",
        (project_id, "Test", "", "active", NOW, NOW),
    )
    conn.execute(
        "INSERT INTO business_milestones (milestone_id, project_id, title, status, order_index, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (milestone_id, project_id, "M1", "active", 1, NOW, NOW),
    )
    conn.execute(
        "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title,"
        " description, work_order_type, status, sequence_order, created_at, updated_at, last_updated_at)"
        " VALUES (?,?,?,?,?,?,'in_progress',1,?,?,?)",
        (work_order_id, project_id, milestone_id, title, "desc", "infrastructure", NOW, NOW, NOW),
    )
    conn.execute(
        "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, description,"
        " status, created_at, updated_at, acceptance_criteria)"
        " VALUES (?,?,?,?,?,'complete',?,?,?)",
        (str(uuid.uuid4()), work_order_id, project_id, "T1", "do it", NOW, NOW, ac),
    )
    conn.commit()
    conn.close()


class TestUnitHelpers:
    def test_authority_evidence_has_passing_when_ac_passes(self):
        tasks = [{"title": "T1", "status": "complete"}]
        ac_results = {"T1": [{"kind": "SQL-CHECK", "expr": "SELECT 1", "passed": True}]}
        text, has_passing = _authority_evidence("abcd1234-0000", tasks, ac_results)
        assert has_passing is True
        assert "SQL-CHECK PASS" in text
        assert "abcd1234" in text

    def test_authority_evidence_no_passing_without_checks(self):
        tasks = [{"title": "T1", "status": "complete"}]
        text, has_passing = _authority_evidence("abcd1234-0000", tasks, {})
        assert has_passing is False  # nothing objective to certify

    def test_authority_evidence_failing_check_is_not_passing(self):
        tasks = [{"title": "T1", "status": "complete"}]
        ac_results = {"T1": [{"kind": "TEST-CHECK", "expr": "tests/x.py", "passed": False}]}
        _, has_passing = _authority_evidence("wo", tasks, ac_results)
        assert has_passing is False


class TestAuthorityCertification:
    def test_squash_merged_wo_with_passing_ac_certifies_from_authority(self, tmp_path, monkeypatch):
        """No commit references the WO id (squash) and no branch diff (post-merge),
        but a passing SQL-CHECK certifies from authority — NOT unreviewable."""
        monkeypatch.setenv("DREAM_STUDIO_VERIFY_MOCK", "1")  # canned graders
        repo = _make_git_repo(tmp_path, ["chore: unrelated squash commit (#999)"])
        db_path = _make_db(tmp_path)
        wo_id = str(uuid.uuid4())
        _seed_wo(db_path, work_order_id=wo_id, title="WO-SQUASHED - x", ac="SQL-CHECK: SELECT 1")
        # Force both git sources empty so only authority evidence remains.
        monkeypatch.setattr(
            "core.work_orders.verify_git._collect_git_commits", lambda *a, **k: None
        )

        as_independent_verifier(monkeypatch, db_path, wo_id)
        with _patch_db(db_path):
            from core.work_orders.verify import verify_work_order

            result = verify_work_order(
                work_order_id=wo_id,
                source_root=repo,
                dream_studio_home=tmp_path,
                planning_root=tmp_path / "planning",
            )

        assert result["ok"] is True
        assert not result.get("unreviewable"), "passing AC should certify, not go unreviewable"
        assert result["certification_basis"] == "authority_evidence"

    def test_no_evidence_at_all_stays_unreviewable(self, tmp_path, monkeypatch):
        """No commit, no branch diff, and NO executable AC → still unreviewable
        (the no-false-done invariant: nothing objective to certify)."""
        monkeypatch.delenv("DREAM_STUDIO_VERIFY_MOCK", raising=False)
        repo = _make_git_repo(tmp_path, ["chore: unrelated"])
        db_path = _make_db(tmp_path)
        wo_id = str(uuid.uuid4())
        _seed_wo(db_path, work_order_id=wo_id, title="WO-NOPE - nothing", ac=None)
        monkeypatch.setattr(
            "core.work_orders.verify_git._collect_git_commits", lambda *a, **k: None
        )

        with _patch_db(db_path):
            from core.work_orders.verify import verify_work_order

            result = verify_work_order(
                work_order_id=wo_id,
                source_root=repo,
                dream_studio_home=tmp_path,
                planning_root=tmp_path / "planning",
            )

        assert result["ok"] is True
        assert result["unreviewable"] is True
        assert result["spawned_work_orders"] == []

    def test_grader_cli_absent_is_unreviewable_not_crash(self, tmp_path, monkeypatch):
        """When the `claude` grader CLI is missing (CI), _spawn_grader raises
        FileNotFoundError. Verify must degrade to an unreviewable verdict instead
        of letting the exception abort the whole run — the regression that turned
        main red on the WO-FIX-VERIFY-GATE merge. A passing AC routes into grading
        via the authority-evidence fallback; a missing grader = unreviewable."""

        def _spawn_grader_missing_cli(_prompt, _profile=None):
            # Mirror the real _spawn_grader(prompt, profile) seam: _run_graders_parallel
            # now passes the role's resolved provider profile as the 2nd arg.
            raise FileNotFoundError("[Errno 2] No such file or directory: 'grader-cli'")

        monkeypatch.delenv("DREAM_STUDIO_VERIFY_MOCK", raising=False)
        monkeypatch.setattr(
            "core.work_orders.verify_graders._spawn_grader", _spawn_grader_missing_cli
        )
        repo = _make_git_repo(tmp_path, ["chore: unrelated"])
        db_path = _make_db(tmp_path)
        wo_id = str(uuid.uuid4())
        _seed_wo(db_path, work_order_id=wo_id, title="WO-X - y", ac="SQL-CHECK: SELECT 1")
        monkeypatch.setattr(
            "core.work_orders.verify_git._collect_git_commits", lambda *a, **k: None
        )

        as_independent_verifier(monkeypatch, db_path, wo_id)
        with _patch_db(db_path):
            from core.work_orders.verify import verify_work_order

            result = verify_work_order(
                work_order_id=wo_id,
                source_root=repo,
                dream_studio_home=tmp_path,
                planning_root=tmp_path / "planning",
            )

        assert result["ok"] is True  # did not crash
        assert result["unreviewable"] is True
        # A missing CLI surfaces every grader as unreviewable (grader_cli_unavailable).
        assert result["unreviewable_graders"]


# ── WO 654a54d7: a verdict says which commits it could not see ─────────────────


def test_the_verdict_names_the_commits_it_could_not_see(tmp_path, monkeypatch):
    """The number that separates a bad fix from an unread one.

    Three verify runs on WO 20796691 re-reported two findings that were false at HEAD,
    because the graded range ended four commits behind it. One grader noticed in prose;
    nothing computed it, and the stored verdict recorded only `evidence_layer`. A failed
    verdict whose range excluded the fix was indistinguishable from a failed verdict
    about the fix.

    Asserted on the STORED verdict, not just the return value, because close and
    merge-check read the artifact rather than the CLI output.
    """
    import json as _json

    monkeypatch.setenv("DREAM_STUDIO_VERIFY_MOCK", "1")
    repo = _make_git_repo(tmp_path, ["chore: unrelated"])
    db_path = _make_db(tmp_path)
    wo_id = str(uuid.uuid4())
    _seed_wo(db_path, work_order_id=wo_id, title="WO-RANGE - x", ac="SQL-CHECK: SELECT 1")
    monkeypatch.setattr("core.work_orders.verify_git._collect_git_commits", lambda *a, **k: None)

    with _patch_db(db_path):
        from core.work_orders.artifacts import get_wo_artifact
        from core.work_orders.verify import verify_work_order

        result = verify_work_order(
            work_order_id=wo_id,
            source_root=repo,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
        )
        stored = _json.loads(get_wo_artifact(wo_id, "review_verdict", db_path=db_path))

    for where, verdict in (("returned", result), ("stored", stored)):
        described = verdict.get("graded_range")
        assert described is not None, f"the {where} verdict does not say what range it graded"
        assert "range" in described, described
        assert "stops_short_of_head" in described or "unavailable" in described, (
            f"the {where} verdict reports a range without saying whether it reaches HEAD, "
            "which is the fact that distinguishes a finding from an unread tree"
        )
