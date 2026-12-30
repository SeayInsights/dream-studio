"""Tests for WO-REVIEW-GATE: ds work-order verify and independent_review close gate."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# `tests/` on the path before importing conftest -- the convention
# tests/unit/test_on_stop_handoff.py already uses for `load_handler`.
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conftest import reviewed_verdict  # noqa: E402

from core.config.sqlite_bootstrap import bootstrap_database  # noqa: E402
from core.work_orders.artifact_envelope import unwrap, wrap  # noqa: E402
from tests.helpers.independent_runner import as_independent_verifier  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
NOW = "2026-01-01T00:00:00.000000Z"


def test_final_branch_tree_excludes_transient_history(tmp_path: Path, monkeypatch) -> None:
    from core.work_orders.verify_git import final_branch_tree_diff

    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        proc = subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, encoding="utf-8"
        )
        assert proc.returncode == 0, proc.stderr
        return proc.stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (repo / "existing.txt").write_text("original\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "base")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    git("switch", "-c", "work")
    (repo / "existing.txt").write_text("temporary edit\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "transient")
    (repo / "existing.txt").write_text("original\n", encoding="utf-8")
    (repo / "delivered.txt").write_text("delivered\n" * 10_000, encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "final")

    monkeypatch.setattr(
        "core.work_orders.range_attribution.attribute_range",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("supplemental tree context must not run ownership attribution")
        ),
    )
    diff, note = final_branch_tree_diff(repo_root=repo)
    assert diff is not None and "delivered.txt" in diff
    assert "existing.txt" not in diff
    assert len(diff) < 4_000, "tree context must not consume the primary diff's budget"
    assert "supplemental current-tree" in str(note)

    (repo / "uncommitted.txt").write_text("unreviewed", encoding="utf-8")
    dirty, reason = final_branch_tree_diff(repo_root=repo)
    assert dirty is None
    assert "working tree" in str(reason)
    (repo / "uncommitted.txt").unlink()

    git("switch", "main")
    (repo / "main-only.txt").write_text("later main", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "advance main")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("switch", "work")
    diverged, reason = final_branch_tree_diff(repo_root=repo)
    assert diverged is None
    assert "not an ancestor" in str(reason)

    git("switch", "-c", "reverted", "main")
    (repo / "existing.txt").write_text("temporary again\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "temporary change")
    (repo / "existing.txt").write_text("original\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "revert temporary change")
    empty_diff, note = final_branch_tree_diff(repo_root=repo)
    assert empty_diff is not None
    assert "no paths differ" in empty_diff
    assert "supplemental" in str(note)


def test_verify_grades_boundary_with_labeled_tree_context(tmp_path: Path) -> None:
    from core.work_orders.verify import verify_work_order

    db_path = _make_db(tmp_path)
    project_id = str(uuid.uuid4())
    milestone_id = str(uuid.uuid4())
    work_order_id = str(uuid.uuid4())
    _seed(db_path, project_id=project_id, milestone_id=milestone_id, work_order_id=work_order_id)
    _add_task(db_path, work_order_id=work_order_id, project_id=project_id, title="T1", desc="do it")
    prompts_seen: dict[str, str] = {}

    def graders(prompts: dict[str, str]) -> dict[str, dict]:
        prompts_seen.update(prompts)
        return {
            "completion": {"passed": True, "completion_score": 1.0, "gaps": []},
            "correctness": {"correctness_passed": True, "correctness_score": 1.0},
            "quality": {"quality_passed": True, "quality_score": 1.0},
        }

    with (
        _patch_db(db_path),
        patch(
            "core.work_orders.delivery_boundary.boundary_diff_text",
            return_value=("HISTORICAL_HUNK" + "x" * 70_000, None),
        ),
        patch(
            "core.work_orders.verify_git.final_branch_tree_diff",
            return_value=("FINAL_TREE_DIFF" + "y" * 12_000, "supplemental current-tree comparison"),
        ),
        patch("core.work_orders.verify_graders._run_graders_parallel", side_effect=graders),
    ):
        result = verify_work_order(
            work_order_id=work_order_id,
            source_root=REPO_ROOT,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
        )

    assert result["ok"] is True
    for role in ("completion", "correctness", "quality"):
        prompt = prompts_seen[role]
        assert prompt.index("FINAL_TREE_DIFF") < prompt.index("HISTORICAL_HUNK")
        assert "supplemental, NOT work-order attribution" in prompt
        assert "RECORDED DELIVERY BOUNDARY: primary attribution" in prompt
    falsification = prompts_seen["falsification"]
    assert falsification.index("HISTORICAL_HUNK") < falsification.index("FINAL_TREE_DIFF")
    assert "RECORDED DELIVERY BOUNDARY: primary attribution" in falsification
    assert "x" * 1_000 in falsification
    assert len(falsification) < 70_000
    assert result["evidence_layer"] == "recorded_boundary_with_tree_context"


def test_combined_graded_range_says_boundary_was_read() -> None:
    from core.work_orders.verify_main import _describe_graded_range

    with patch(
        "core.work_orders.delivery_boundary.boundary_commit_range",
        return_value=("HEAD~1..HEAD", None),
    ):
        described = _describe_graded_range(
            "wo",
            repo_root=REPO_ROOT,
            db_path=None,
            evidence_layer="recorded_boundary_with_tree_context",
        )
    assert described["boundary_was_read"] is True
    assert described["range_is_what_was_graded"] is False
    assert "alongside supplemental" in described["undetermined"]
    assert "was not read" not in described["undetermined"]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "state" / "studio.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    bootstrap_database(db_path)
    return db_path


@contextmanager
def _patch_db(db_path: Path):
    fake_paths = MagicMock()
    fake_paths.sqlite_path = db_path
    with patch("interfaces.cli.ds.resolve_installed_runtime_paths", return_value=fake_paths):
        yield


def _stored_verdict(work_order_id: str, planning_root: Path, tmp_path: Path) -> str:
    """The verdict as the close gate would find it, from whichever store holds it.

    Tests must assert the CONTRACT ("a gate can read this work order's verdict"),
    not the STORE. Asserting the disk file specifically is how the artifact write
    losing a lock race stayed invisible for a month: the fallback kept the disk
    assertion green while the authority stayed empty, and `ds project state` --
    which reads only the authority -- saw nothing.
    """
    from core.work_orders.close_shared import _artifact_with_envelope

    content, _envelope = _artifact_with_envelope(
        work_order_id,
        planning_root / "work-orders" / work_order_id,
        "review_verdict",
        tmp_path / "state" / "studio.db",
    )
    assert content is not None, (
        f"no review_verdict for {work_order_id} in the authority OR on disk -- "
        f"the close gate would refuse this work order"
    )
    return content


def _seed(
    db_path: Path,
    *,
    project_id: str,
    milestone_id: str,
    work_order_id: str,
    wo_type: str = "cleanup",
) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT OR IGNORE INTO business_projects"
        " (project_id, name, description, status, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?)",
        (project_id, "Test", "", "active", NOW, NOW),
    )
    conn.execute(
        "INSERT OR IGNORE INTO business_milestones"
        " (milestone_id, project_id, title, status, order_index, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (milestone_id, project_id, "M1", "active", 1, NOW, NOW),
    )
    conn.execute(
        "INSERT INTO business_work_orders"
        " (work_order_id, project_id, milestone_id, title, description,"
        "  work_order_type, status, sequence_order, created_at, updated_at, last_updated_at)"
        " VALUES (?,?,?,?,?,?,'in_progress',1,?,?,?)",
        (work_order_id, project_id, milestone_id, "Test WO", "desc", wo_type, NOW, NOW, NOW),
    )
    conn.commit()
    conn.close()


def _mark_pushed(db_path: Path, work_order_id: str) -> None:
    """Move a work order seeded by `_seed()` (which leaves it at 'in_progress') to
    'pushed', the phase close_work_order requires before it will evaluate any other
    gate. `_seed()` itself stays at 'in_progress' because most of its callers in this
    file only call verify_work_order(), which does not gate on phase.
    """
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "UPDATE business_work_orders SET status = 'pushed' WHERE work_order_id = ?",
        (work_order_id,),
    )
    conn.commit()
    conn.close()


def _add_task(
    db_path: Path,
    *,
    work_order_id: str,
    project_id: str,
    title: str,
    desc: str,
    acceptance_criteria: str = "",
) -> str:
    task_id = str(uuid.uuid4())
    conn = sqlite3.connect(str(db_path))
    has_ac = any(
        r[1] == "acceptance_criteria"
        for r in conn.execute("PRAGMA table_info(business_tasks)").fetchall()
    )
    if has_ac and acceptance_criteria:
        conn.execute(
            "INSERT INTO business_tasks"
            " (task_id, work_order_id, project_id, title, description,"
            "  acceptance_criteria, status, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,'complete',?,?)",
            (task_id, work_order_id, project_id, title, desc, acceptance_criteria, NOW, NOW),
        )
    else:
        conn.execute(
            "INSERT INTO business_tasks"
            " (task_id, work_order_id, project_id, title, description,"
            "  status, created_at, updated_at)"
            " VALUES (?,?,?,?,?,'complete',?,?)",
            (task_id, work_order_id, project_id, title, desc, NOW, NOW),
        )
    conn.commit()
    conn.close()
    return task_id


# ---------------------------------------------------------------------------
# verify_work_order: no commits found → passed=False (mock gap insertion)
# ---------------------------------------------------------------------------


def test_verify_no_commits_mock_gap(tmp_path: pytest.TempPathFactory) -> None:
    """With DREAM_STUDIO_VERIFY_MOCK=1, mock passes. No gaps, no WOs created."""
    db_path = _make_db(tmp_path)
    project_id = str(uuid.uuid4())
    milestone_id = str(uuid.uuid4())
    work_order_id = str(uuid.uuid4())
    _seed(db_path, project_id=project_id, milestone_id=milestone_id, work_order_id=work_order_id)
    _add_task(db_path, work_order_id=work_order_id, project_id=project_id, title="T1", desc="do it")

    planning_root = tmp_path / "planning"
    with _patch_db(db_path):
        with patch.dict(os.environ, {"DREAM_STUDIO_VERIFY_MOCK": "1"}):
            from core.work_orders.verify import verify_work_order

            result = verify_work_order(
                work_order_id=work_order_id,
                source_root=REPO_ROOT,
                dream_studio_home=tmp_path,
                planning_root=planning_root,
            )

    assert result["ok"] is True
    assert result["passed"] is True
    assert result["spawned_work_orders"] == []
    # THE VERDICT MUST BE READABLE BY THE GATE THAT CONSULTS IT -- asserted through
    # `_artifact_with_envelope`, the same dual-store reader close_gates uses, rather
    # than against one store. This test used to require the DISK file specifically,
    # which passed only because the authority write was losing a lock race and
    # falling back (WO-ARTIFACT-LOCK-FALLBACK / fd981a32). It pinned the symptom.
    data = json.loads(_stored_verdict(work_order_id, planning_root, tmp_path))
    assert data["passed"] is True


# ---------------------------------------------------------------------------
# verify_work_order: mock fixture with gaps → gap WOs created in SQLite
# ---------------------------------------------------------------------------


def test_verify_gap_creates_work_orders(tmp_path: pytest.TempPathFactory) -> None:
    """When parallel graders return a completion result with gaps[], verify inserts
    new WOs under the same milestone."""
    db_path = _make_db(tmp_path)
    project_id = str(uuid.uuid4())
    milestone_id = str(uuid.uuid4())
    work_order_id = str(uuid.uuid4())
    _seed(db_path, project_id=project_id, milestone_id=milestone_id, work_order_id=work_order_id)
    _add_task(db_path, work_order_id=work_order_id, project_id=project_id, title="T1", desc="do it")

    grader_results = {
        "completion": {
            "passed": False,
            "completion_score": 0.0,
            "tasks_verified": [
                {"task_title": "T1", "evidence": "not found in diff", "verdict": "missing"}
            ],
            "summary": "Task T1 was not addressed.",
            "gaps": [
                {
                    "title": "Fix missing T1 implementation",
                    "description": "T1 was not done",
                    "work_order_type": "cleanup",
                    "tasks": [
                        {
                            "title": "Implement T1",
                            "description": "Add the missing code",
                            "acceptance_criteria": "TEST-CHECK: tests/unit/test_wo_verify.py::test_placeholder",
                        },
                    ],
                }
            ],
        },
        "correctness": {
            "correctness_passed": True,
            "correctness_score": 1.0,
            "violations": [],
            "coverage_gaps": [],
            "migration_gaps": [],
        },
        "quality": {
            "quality_passed": True,
            "quality_score": 1.0,
            "issues": [],
        },
    }

    planning_root = tmp_path / "planning"
    with _patch_db(db_path):
        with patch(
            "core.work_orders.verify_graders._run_graders_parallel", return_value=grader_results
        ):
            with patch(
                "core.work_orders.verify_git._collect_git_commits",
                return_value="diff --git a/fake.py b/fake.py\n+# change",
            ):
                from core.work_orders.verify import verify_work_order

                result = verify_work_order(
                    work_order_id=work_order_id,
                    source_root=REPO_ROOT,
                    dream_studio_home=tmp_path,
                    planning_root=planning_root,
                )

    # CONTRACT CHANGED (WO-GAP-FANOUT, operator ruling 2026-08-26). A FAILING verdict on
    # an OPEN work order means the gap is that work order's own unfinished work, so it
    # lands as a TASK on it instead of a sibling work order. Spawning a sibling declared
    # the reviewed work order complete and re-homed its remainder, routing around the
    # tasks_done gate. The guarantee this test protects — a gap produces trackable work
    # attached to the right thing — is unchanged; only its shape is.
    assert result["ok"] is True
    assert result["passed"] is False
    # ATTACHED, AND IN THE LIST THAT SAYS SO. When this test was first updated for the
    # new contract it asserted the parent's id inside spawned_work_orders -- documenting
    # the change in a comment while encoding the conflation in the assertion. Nothing was
    # spawned, so spawned_work_orders is empty and the record lives in attached_gap_tasks.
    assert result["spawned_work_orders"] == [], "nothing was spawned; nothing may claim to be"
    assert len(result["attached_gap_tasks"]) == 1
    record = result["attached_gap_tasks"][0]
    assert record["attached_to_reviewed"] is True
    assert record["work_order_id"] == work_order_id, "the gap belongs to the reviewed WO"
    assert record["tasks_added"] >= 1

    conn = sqlite3.connect(str(db_path))
    # NO sibling was created for this project.
    siblings = conn.execute(
        "SELECT COUNT(*) FROM business_work_orders WHERE project_id = ? AND work_order_id != ?",
        (project_id, work_order_id),
    ).fetchone()[0]
    assert siblings == 0

    # And the gap's task is on the reviewed work order, alongside its original task.
    titles = {
        r[0]
        for r in conn.execute(
            "SELECT title FROM business_tasks WHERE work_order_id = ?", (work_order_id,)
        ).fetchall()
    }
    assert "Implement T1" in titles, f"the gap task must be attached; got {titles}"
    conn.close()


# ---------------------------------------------------------------------------
# independent_review close gate: missing verdict → blocked
# ---------------------------------------------------------------------------


def test_close_gate_missing_verdict_blocks(tmp_path: pytest.TempPathFactory) -> None:
    """close gate 'independent_review' blocks when review-verdict.json is absent."""
    from core.work_orders.close import run_gate_check

    conn = MagicMock()
    planning_root = tmp_path / "planning"
    work_order_id = str(uuid.uuid4())
    project_id = str(uuid.uuid4())

    passed, reason = run_gate_check(
        "independent_review",
        planning_root=planning_root,
        work_order_id=work_order_id,
        project_id=project_id,
        conn=conn,
    )
    assert passed is False
    assert "review-verdict.json not found" in reason
    assert "work-order verify" in reason


# ---------------------------------------------------------------------------
# independent_review close gate: passed=false verdict → blocked with summary
# ---------------------------------------------------------------------------


def test_close_gate_failed_verdict_blocks(tmp_path: pytest.TempPathFactory) -> None:
    """close gate 'independent_review' blocks when verdict has passed=false."""
    from core.work_orders.close import run_gate_check

    conn = MagicMock()
    work_order_id = str(uuid.uuid4())
    project_id = str(uuid.uuid4())
    planning_root = tmp_path / "planning"
    wo_dir = planning_root / "work-orders" / work_order_id
    wo_dir.mkdir(parents=True)
    spawned_id = str(uuid.uuid4())
    # WO-VERIFY-PROVENANCE: model a genuine (enveloped) verify-produced verdict so
    # WO 175299fc: and a SECOND provenance layer landed later --
    # which broke this test again in the same way. `reviewed_verdict` is where that
    # shape lives now, so the third layer is one edit rather than six.
    # the gate reaches the "review failed" check instead of the provenance check.
    stored = wrap(
        json.dumps(
            reviewed_verdict(
                {
                    "passed": False,
                    "summary": "Task T1 was missing.",
                    "spawned_work_orders": [
                        {"work_order_id": spawned_id, "title": "Fix T1", "type": "cleanup"}
                    ],
                }
            )
        ),
        generator="ds work-order verify",
        head_commit_sha=None,
    )
    (wo_dir / "review-verdict.json").write_text(stored, encoding="utf-8")

    passed, reason = run_gate_check(
        "independent_review",
        planning_root=planning_root,
        work_order_id=work_order_id,
        project_id=project_id,
        conn=conn,
    )
    assert passed is False
    assert "review failed" in reason
    assert spawned_id in reason


# ---------------------------------------------------------------------------
# independent_review close gate: passed=true → allowed
# ---------------------------------------------------------------------------


def test_close_gate_passed_verdict_allows(tmp_path: pytest.TempPathFactory) -> None:
    """close gate 'independent_review' passes when verdict has passed=true."""
    from core.work_orders.close import run_gate_check

    conn = MagicMock()
    work_order_id = str(uuid.uuid4())
    project_id = str(uuid.uuid4())
    planning_root = tmp_path / "planning"
    wo_dir = planning_root / "work-orders" / work_order_id
    wo_dir.mkdir(parents=True)
    # WO-VERIFY-PROVENANCE: model a genuine (enveloped) verify-produced verdict so
    # WO 175299fc: and a SECOND provenance layer landed later --
    # which broke this test again in the same way. `reviewed_verdict` is where that
    # shape lives now, so the third layer is one edit rather than six.
    # the gate reaches the passed-verdict check instead of the provenance check.
    stored = wrap(
        json.dumps(
            reviewed_verdict(
                {
                    "passed": True,
                    "summary": "All tasks addressed.",
                    "spawned_work_orders": [],
                }
            )
        ),
        generator="ds work-order verify",
        head_commit_sha=None,
    )
    (wo_dir / "review-verdict.json").write_text(stored, encoding="utf-8")

    passed, reason = run_gate_check(
        "independent_review",
        planning_root=planning_root,
        work_order_id=work_order_id,
        project_id=project_id,
        conn=conn,
    )
    assert passed is True
    assert reason == ""


# ---------------------------------------------------------------------------
# ds project state shows spawned gap WOs
# ---------------------------------------------------------------------------


def test_spawned_gap_wos_visible_in_project(tmp_path: pytest.TempPathFactory) -> None:
    """Gap WOs inserted by verify show up in business_work_orders for the project."""
    db_path = _make_db(tmp_path)
    project_id = str(uuid.uuid4())
    milestone_id = str(uuid.uuid4())
    work_order_id = str(uuid.uuid4())
    _seed(db_path, project_id=project_id, milestone_id=milestone_id, work_order_id=work_order_id)
    _add_task(db_path, work_order_id=work_order_id, project_id=project_id, title="T1", desc="do it")

    grader_results = {
        "completion": {
            "passed": False,
            "completion_score": 0.0,
            "tasks_verified": [],
            "summary": "Gap found.",
            "gaps": [
                {
                    "title": "Gap WO Alpha",
                    "description": "needs fixing",
                    "work_order_type": "infrastructure",
                    "tasks": [
                        {
                            "title": "Fix alpha",
                            "description": "do the fix",
                            "acceptance_criteria": "TEST-CHECK: tests/unit/test_wo_verify.py::test_placeholder",
                        }
                    ],
                }
            ],
        },
        "correctness": {
            "correctness_passed": True,
            "correctness_score": 1.0,
            "violations": [],
            "coverage_gaps": [],
            "migration_gaps": [],
        },
        "quality": {
            "quality_passed": True,
            "quality_score": 1.0,
            "issues": [],
        },
    }

    planning_root = tmp_path / "planning"
    with _patch_db(db_path):
        with patch(
            "core.work_orders.verify_graders._run_graders_parallel", return_value=grader_results
        ):
            with patch(
                "core.work_orders.verify_git._collect_git_commits",
                return_value="diff --git a/fake.py b/fake.py\n+# change",
            ):
                from core.work_orders.verify import verify_work_order

                result = verify_work_order(
                    work_order_id=work_order_id,
                    source_root=REPO_ROOT,
                    dream_studio_home=tmp_path,
                    planning_root=planning_root,
                )

    # CONTRACT CHANGED (WO-GAP-FANOUT): a failing verdict on an open work order attaches
    # the gap as a task rather than spawning a sibling, so the project still holds ONE
    # work order. Visibility is preserved — the work is on the work order it belongs to.
    #
    # And it is visible in the RIGHT place. close_gates prints spawned_work_orders as
    # "Gap WOs", so the reviewed work order appearing there made a close name the work
    # order being closed as its own blocking gap.
    assert result["spawned_work_orders"] == [], "the reviewed WO must not appear as its own spawn"
    assert result["attached_gap_tasks"][0]["work_order_id"] == work_order_id
    conn = sqlite3.connect(str(db_path))
    count = conn.execute(
        "SELECT COUNT(*) FROM business_work_orders WHERE project_id = ?",
        (project_id,),
    ).fetchone()[0]
    assert count == 1  # the reviewed WO absorbed its own gap

    # The gap is visible as a TASK on the reviewed work order rather than as a sibling
    # work order title. Same guarantee — the finding is trackable and attached to the
    # thing it is about — asserted where it now lives.
    task_titles = [
        r[0]
        for r in conn.execute(
            "SELECT title FROM business_tasks WHERE work_order_id = ?", (work_order_id,)
        ).fetchall()
    ]
    # "Gap WO Alpha" was the CONTAINER's title when a gap became a sibling work order.
    # Attached, the gap contributes its TASKS — so the thing to assert is the work
    # itself ("Fix alpha"), sitting beside the work order's original task.
    assert (
        "Fix alpha" in task_titles
    ), f"the gap's work must be attached to the reviewed WO; got {task_titles}"
    assert "T1" in task_titles, "and the work order's own original task is still there"
    conn.close()


# ---------------------------------------------------------------------------
# _COMPLETION_PROMPT_TEMPLATE: work_order_type field and behavioral AC block
# Acceptance: template structure contracts proven; work_order_type appears in
# formatted output; behavioral AC check triggers and suppression conditions
# are both stated in the template.
# ---------------------------------------------------------------------------


def test_completion_prompt_template_contains_work_order_type_placeholder() -> None:
    """{work_order_type} placeholder is present in _COMPLETION_PROMPT_TEMPLATE."""
    from core.work_orders.verify import _COMPLETION_PROMPT_TEMPLATE

    assert "{work_order_type}" in _COMPLETION_PROMPT_TEMPLATE


def test_completion_prompt_template_work_order_type_interpolates() -> None:
    """Formatting the template with a known type produces a string containing that type."""
    from core.work_orders.verify import _COMPLETION_PROMPT_TEMPLATE

    rendered = _COMPLETION_PROMPT_TEMPLATE.format(
        title="Test WO",
        work_order_id="test-id",
        work_order_type="infrastructure",
        task_list="- T1",
        git_diff="diff",
        # WO-MULTIROOT-REVIEW task 9 added this placeholder. I enumerated the formatters
        # before adding it and reported finding "all three" -- there were four, and this
        # is the fourth. A grep for the template name found it; my enumeration had
        # stopped at the non-test callers.
        direction_context="  (test: no surrounding work orders)",
        # WO-DETERMINISTIC-FIRST added `{computed_facts}`, and this fourth formatter was
        # missed AGAIN -- the same omission the comment above records, at the same site,
        # one milestone later. The remedy recorded last time was "grep for the template
        # name", which is a habit rather than a mechanism, and habits do not survive a
        # milestone. `test_every_placeholder_has_a_supplier` below is the mechanism.
        computed_facts="  (test: no computed facts)",
    )
    assert "infrastructure" in rendered


def test_every_placeholder_has_a_supplier() -> None:
    """Adding a placeholder to the completion template must break something immediately.

    Twice now a placeholder was added to `_COMPLETION_PROMPT_TEMPLATE` and a formatter was
    left behind, and both times the omission was found later by someone running a suite
    they had no reason to run. `str.format` raises `KeyError` only for the caller that runs,
    so a formatter nobody exercises stays broken silently -- and the test above IS that
    formatter.

    This derives the placeholder names from the template rather than listing them, so a new
    placeholder fails here on the commit that introduces it, naming the field that has no
    supplier. It is the enumeration the comment above says was done by hand and got wrong.
    """
    import string

    from core.work_orders.verify import _COMPLETION_PROMPT_TEMPLATE

    placeholders = {
        field for _, field, _, _ in string.Formatter().parse(_COMPLETION_PROMPT_TEMPLATE) if field
    }
    assert placeholders, "the template has no placeholders -- has it been replaced?"

    # Render with every derived name supplied. A missing one raises KeyError here, on the
    # change that adds it, rather than in whichever unrelated suite runs next.
    rendered = _COMPLETION_PROMPT_TEMPLATE.format(**{name: f"<{name}>" for name in placeholders})
    for name in placeholders:
        assert f"<{name}>" in rendered, f"{name} is parsed but never rendered"


def test_completion_prompt_template_behavioral_ac_check_mentions_triggering_types() -> None:
    """Template's behavioral AC block names 'feature' and 'infrastructure' as trigger types."""
    from core.work_orders.verify import _COMPLETION_PROMPT_TEMPLATE

    assert "feature" in _COMPLETION_PROMPT_TEMPLATE
    assert "infrastructure" in _COMPLETION_PROMPT_TEMPLATE


def test_completion_prompt_template_behavioral_ac_check_not_emit_conditions() -> None:
    """Template documents that the AC gap must NOT be emitted when AC is already present."""
    from core.work_orders.verify import _COMPLETION_PROMPT_TEMPLATE

    assert "Do NOT emit" in _COMPLETION_PROMPT_TEMPLATE
    assert "already present" in _COMPLETION_PROMPT_TEMPLATE


# ---------------------------------------------------------------------------
# WO-REVIEW-TRACEABILITY T4: unreviewable grader is NOT a certified pass.
#   - unreviewable + passing executable AC  → close PROCEEDS (AC gate compensates)
#   - unreviewable + failing/absent AC      → close BLOCKED  (the #358 false-done guard)
# ---------------------------------------------------------------------------


def test_unreviewable_with_passing_ac_proceeds(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unreviewable grader + passing executable AC → close PROCEEDS (AC gate compensates).

    WO-REVIEW-TRACEABILITY T4: an unreviewable independent_review verdict is NOT a
    certified pass (close.py returns it as a gate failure). Close proceeds here ONLY
    because the always-on executable-AC gate passes — the unreviewable gate failure is
    bypassed when, and only when, every executable check passes. The dangerous
    pre-WO-REVIEW-TRACEABILITY behavior (unreviewable ALONE → proceed) is asserted
    against by test_unreviewable_without_ac_blocks_close below and by
    tests/integration/test_review_traceability.py::test_unreviewable_blocks_close.
    """
    # This test's premise is the UNREVIEWABLE flow — the conftest-level
    # DREAM_STUDIO_VERIFY_MOCK default (hermetic passing graders) must not apply.
    monkeypatch.delenv("DREAM_STUDIO_VERIFY_MOCK", raising=False)
    db_path = _make_db(tmp_path)
    project_id = str(uuid.uuid4())
    milestone_id = str(uuid.uuid4())
    work_order_id = str(uuid.uuid4())
    # 'infrastructure' type has post_build_gate = 'independent_review'
    _seed(
        db_path,
        project_id=project_id,
        milestone_id=milestone_id,
        work_order_id=work_order_id,
        wo_type="infrastructure",
    )
    # Add a passing SQL-CHECK so the always-on AC gate passes.
    # The project row is already inserted by _seed() above.
    _add_task(
        db_path,
        work_order_id=work_order_id,
        project_id=project_id,
        title="T1",
        desc="do it",
        acceptance_criteria=(
            f"SQL-CHECK: SELECT COUNT(*) FROM business_projects WHERE project_id='{project_id}'"
        ),
    )

    # close accepts only pushed/ci_issues; _seed() leaves the WO at in_progress, and
    # the phase is not what this test checks.
    _mark_pushed(db_path, work_order_id)
    # 'pushed' is also past review, so close's lane_review gate refuses a WO
    # with no dispatch on record; a clean (empty) dispatch keeps this test about the
    # unreviewable-verdict-plus-passing-AC contract, not about lane review.

    as_independent_verifier(monkeypatch, db_path, work_order_id)
    planning_root = tmp_path / "planning"
    mock_no_summary = {"unreviewable": True, "reason": "grader_no_summary"}

    with (
        _patch_db(db_path),
        patch(
            "core.work_orders.verify_graders._collect_grader",
            return_value=mock_no_summary,
        ),
        patch(
            "core.work_orders.verify_graders._spawn_grader",
            return_value=MagicMock(),
        ),
        patch(
            "core.work_orders.verify_git._collect_git_commits",
            return_value="diff --git a/fake.py b/fake.py\n+# change",
        ),
    ):
        from core.work_orders.close import close_work_order

        result = close_work_order(
            work_order_id=work_order_id,
            source_root=REPO_ROOT,
            dream_studio_home=tmp_path,
            planning_root=planning_root,
        )

    assert result["ok"] is True, f"Expected ok=True, got: {result}"
    assert result.get("forced") is False
    assert "verify_warning" in result

    # The verdict must record unreviewable_graders -- read through the gate's reader,
    # not from a chosen store (see _stored_verdict).
    data = json.loads(_stored_verdict(work_order_id, planning_root, tmp_path))
    assert data["unreviewable"] is True
    assert "unreviewable_graders" in data
    assert len(data["unreviewable_graders"]) > 0


def test_unreviewable_without_ac_blocks_close(tmp_path: pytest.TempPathFactory) -> None:
    """Unreviewable grader + failing executable AC → close is BLOCKED.

    The inverse of test_unreviewable_with_passing_ac_proceeds and the unit-level guard
    against the #358 false-done hole: an unreviewable independent_review verdict must
    never act as a certified pass. With no PASSING executable check to compensate,
    close_work_order must return ok=False without force=True — the AC gate is the
    authoritative blocker.
    """
    db_path = _make_db(tmp_path)
    project_id = str(uuid.uuid4())
    milestone_id = str(uuid.uuid4())
    work_order_id = str(uuid.uuid4())
    # 'infrastructure' type has post_build_gate = 'independent_review'
    _seed(
        db_path,
        project_id=project_id,
        milestone_id=milestone_id,
        work_order_id=work_order_id,
        wo_type="infrastructure",
    )
    # A FAILING SQL-CHECK: this project_id does not exist, so COUNT = 0 → falsy →
    # the always-on AC gate fails. There is no passing check to compensate.
    _add_task(
        db_path,
        work_order_id=work_order_id,
        project_id=project_id,
        title="T1",
        desc="do it",
        acceptance_criteria=(
            "SQL-CHECK: SELECT COUNT(*) FROM business_projects"
            " WHERE project_id='does-not-exist-00000000'"
        ),
    )

    # close accepts only pushed/ci_issues; _seed() leaves the WO at in_progress, and
    # the phase is not what this test checks.
    _mark_pushed(db_path, work_order_id)

    planning_root = tmp_path / "planning"
    mock_no_summary = {"unreviewable": True, "reason": "grader_no_summary"}

    with (
        _patch_db(db_path),
        patch(
            "core.work_orders.verify_graders._collect_grader",
            return_value=mock_no_summary,
        ),
        patch(
            "core.work_orders.verify_graders._spawn_grader",
            return_value=MagicMock(),
        ),
        patch(
            "core.work_orders.verify_git._collect_git_commits",
            return_value="diff --git a/fake.py b/fake.py\n+# change",
        ),
    ):
        from core.work_orders.close import close_work_order

        result = close_work_order(
            work_order_id=work_order_id,
            source_root=REPO_ROOT,
            dream_studio_home=tmp_path,
            planning_root=planning_root,
        )

    assert (
        result["ok"] is False
    ), f"Expected close BLOCKED (unreviewable + failing AC); got ok=True: {result}"
    # The AC gate must be the blocker — unreviewable alone must not pass the close.
    assert any(
        "executable_ac" in f for f in result.get("failures", [])
    ), f"Expected an executable_ac failure in the block reasons; got: {result.get('failures')}"


# ---------------------------------------------------------------------------
# _run_sql_checks: pass path
# ---------------------------------------------------------------------------


def test_sql_check_pass(tmp_path: pytest.TempPathFactory) -> None:
    """SQL-CHECK query returning a non-zero count gives passed=True."""
    db_path = _make_db(tmp_path)

    import sqlite3 as _sqlite3

    conn = _sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO business_projects"
        " (project_id, name, description, status, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?)",
        ("sql-check-test-id", "SQLCheck", "", "active", NOW, NOW),
    )
    conn.commit()
    conn.close()

    from core.work_orders.verify import _run_sql_checks

    tasks = [
        {
            "title": "T1",
            "description": "insert a row",
            "acceptance_criteria": (
                "SQL-CHECK: SELECT COUNT(*) FROM business_projects"
                " WHERE project_id='sql-check-test-id'"
            ),
        }
    ]
    results = _run_sql_checks(tasks, db_path)
    assert "T1" in results
    assert len(results["T1"]) == 1
    assert results["T1"][0]["passed"] is True
    assert results["T1"][0]["error"] is None


# ---------------------------------------------------------------------------
# _run_sql_checks: fail path
# ---------------------------------------------------------------------------


def test_sql_check_fail(tmp_path: pytest.TempPathFactory) -> None:
    """SQL-CHECK query returning zero gives passed=False."""
    db_path = _make_db(tmp_path)

    from core.work_orders.verify import _run_sql_checks

    tasks = [
        {
            "title": "T1",
            "description": "check absent row",
            "acceptance_criteria": (
                "SQL-CHECK: SELECT COUNT(*) FROM business_projects"
                " WHERE project_id='does-not-exist'"
            ),
        }
    ]
    results = _run_sql_checks(tasks, db_path)
    assert "T1" in results
    assert results["T1"][0]["passed"] is False
    assert results["T1"][0]["error"] is None


def test_verify_subprocess_calls_force_utf8_encoding() -> None:
    """WO a48ec9a2 regression: every subprocess.run/Popen in verify.py must pin
    encoding='utf-8' so a grader/git/pytest output byte that isn't valid cp1252
    (e.g. 0x90 on Windows) cannot crash the reader thread and degrade the verdict."""
    import ast

    src = (Path(__file__).resolve().parents[2] / "core" / "work_orders" / "verify.py").read_text(
        encoding="utf-8"
    )
    offenders: list[int] = []
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Call):
            func = node.func
            if (
                getattr(func, "attr", None) in ("run", "Popen")
                and getattr(getattr(func, "value", None), "id", None) == "subprocess"
            ):
                kwargs = {kw.arg for kw in node.keywords}
                if "encoding" not in kwargs:
                    offenders.append(node.lineno)
    assert not offenders, f"subprocess calls in verify.py missing encoding= at lines {offenders}"


# ---------------------------------------------------------------------------
# WO-GRADER-RETRY-NONJSON: a grader that returns non-JSON (prose) on the first
# call must be retried, not left as a 0.0-score false-FAIL.
# ---------------------------------------------------------------------------


def test_grader_retries_on_non_json_and_recovers() -> None:
    """A first-call non-JSON (_grader_error) result is retried once; a clean
    retry result replaces it. Without this the prose reply defaults the score to
    0.0 and false-FAILs the WO (WO-GAP-DEDUPE-CLASS needed 3 manual verify runs)."""
    from core.work_orders.verify import _run_graders_parallel

    valid = {"completion_passed": True, "completion_score": 1.0}
    collect = MagicMock(
        side_effect=[
            {"_grader_error": "Grader returned non-JSON.\nRaw:\nAll tests pass, verified."},
            valid,
        ]
    )
    with (
        patch.dict(os.environ, {}, clear=False),
        patch("core.work_orders.verify_graders._spawn_grader", return_value=MagicMock()),
        patch("core.work_orders.verify_graders._collect_grader", collect),
    ):
        os.environ.pop("DREAM_STUDIO_VERIFY_MOCK", None)
        results = _run_graders_parallel({"completion": "prompt"})

    # The retry now reports how many attempts it took, so compare the VERDICT rather than
    # the whole dict: a verdict that landed first time and one that needed eleven tries are
    # different facts about provider health, and collapsing them hides a degrading provider
    # until it fails outright.
    recovered = {k: v for k, v in results["completion"].items() if k != "grader_attempts"}
    assert recovered == valid, "non-JSON first call must be recovered by the retry"
    assert results["completion"].get("grader_attempts") == 2, (
        "a recovery must say it took a second attempt, or a provider degrading toward "
        f"failure looks identical to a healthy one: {results['completion']}"
    )
    assert collect.call_count == 2, "grader must be retried exactly once on non-JSON"


def test_grader_cli_unavailable_is_not_retried() -> None:
    """When the CLI is absent (spawn raises FileNotFoundError), the grader is
    unreviewable and NOT retried — a re-spawn cannot recover a missing binary."""
    from core.work_orders.verify import _run_graders_parallel

    spawn = MagicMock(side_effect=FileNotFoundError("claude"))
    collect = MagicMock()
    with (
        patch("core.work_orders.verify_graders._spawn_grader", spawn),
        patch("core.work_orders.verify_graders._collect_grader", collect),
    ):
        os.environ.pop("DREAM_STUDIO_VERIFY_MOCK", None)
        results = _run_graders_parallel({"completion": "prompt"})

    assert results["completion"].get("reason") == "grader_cli_unavailable"
    assert collect.call_count == 0, "absent CLI must not be collected or retried"


def test_run_graders_passes_resolved_per_role_profile_to_spawn() -> None:
    """gap 592794f0: each role's spawn receives the provider profile resolved by
    config.grader_profiles.resolve_grader_profile(role) as its 2nd arg — the per-role
    wiring — not a hardcoded default. Guards against a silent regression back to a
    single global provider."""
    from core.work_orders.verify import _run_graders_parallel

    spawn = MagicMock(return_value=MagicMock())
    collect = MagicMock(return_value={"completion_score": 1.0})
    with (
        patch("core.work_orders.verify_graders._spawn_grader", spawn),
        patch("core.work_orders.verify_graders._collect_grader", collect),
    ):
        os.environ.pop("DREAM_STUDIO_VERIFY_MOCK", None)
        _run_graders_parallel({"completion": "prompt"})

    assert spawn.call_count >= 1, "the grader must be spawned"
    _prompt, profile = spawn.call_args.args
    assert isinstance(profile, dict) and profile.get(
        "command"
    ), "spawn must receive the role's resolved provider profile, not None/default"


def test_oversized_review_input_is_bounded_and_disclosed(tmp_path: Path, monkeypatch) -> None:
    """A change larger than the review budget reaches the judgment graders bounded, says so
    to them and in the verdict, keeps the newest commits, and the grader that refuses an
    oversize prompt is reported as unreviewable with a remedy, never as a pass."""
    from core.work_orders import verify_main
    from core.work_orders.verify import verify_work_order

    # The suite defaults to mock graders; this test is about the real unreviewable branch.
    monkeypatch.delenv("DREAM_STUDIO_VERIFY_MOCK", raising=False)
    db_path = _make_db(tmp_path)
    project_id, milestone_id, work_order_id = (str(uuid.uuid4()) for _ in range(3))
    _seed(db_path, project_id=project_id, milestone_id=milestone_id, work_order_id=work_order_id)
    _add_task(db_path, work_order_id=work_order_id, project_id=project_id, title="T1", desc="do it")
    old = "=== commit " + "a" * 40 + " ===\nOLDEST_HUNK" + "o" * 300_000 + "\n"
    new = "=== commit " + "b" * 40 + " ===\nNEWEST_HUNK" + "n" * 1_000 + "\n"
    prompts_seen: dict[str, str] = {}

    def graders(prompts: dict[str, str]) -> dict[str, dict]:
        prompts_seen.update(prompts)
        too_long = {"_grader_error": "Grader returned non-JSON.\nRaw:\nPrompt is too long"}
        return {"completion": too_long, "correctness": too_long, "quality": too_long}

    with (
        _patch_db(db_path),
        patch(
            "core.work_orders.verify_main._collect_git_commits", return_value=old + new, create=True
        ),
        patch(
            "core.work_orders.delivery_boundary.boundary_diff_text", return_value=(old + new, None)
        ),
        patch("core.work_orders.verify_graders._run_graders_parallel", side_effect=graders),
    ):
        result = verify_work_order(
            work_order_id=work_order_id,
            source_root=REPO_ROOT,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
        )

    assert result["ok"] is True
    for role in ("completion", "correctness", "quality"):
        prompt = prompts_seen[role]
        assert "REVIEW INPUT BOUNDED" in prompt
        assert "NEWEST_HUNK" in prompt and "OLDEST_HUNK" not in prompt
        assert len(prompt) < verify_main._REVIEW_DIFF_BUDGET + 40_000
    assert result["review_diff_bounded"] and "NOT reviewed" in result["review_diff_bounded"]
    assert result["passed"] is False and result["unreviewable"] is True
    assert "bind-checkout" in result["summary"]


def test_a_change_within_the_review_budget_is_handed_over_whole(tmp_path: Path) -> None:
    from core.work_orders.verify_main import budget_falsification_diff

    small = "=== commit " + "a" * 40 + " ===\nHUNK\n"
    assert budget_falsification_diff(small, budget=250_000) == (small, False)


def test_verify_hands_its_planning_root_to_the_deterministic_facts(tmp_path: Path) -> None:
    """`artifact_provenance` falls back to <cwd>/.planning when it is not given the planning
    root, so under --planning-root it reported "ABSENT" as ground truth."""
    from core.work_orders.verify import verify_work_order

    db_path = _make_db(tmp_path)
    project_id, milestone_id, work_order_id = (str(uuid.uuid4()) for _ in range(3))
    _seed(db_path, project_id=project_id, milestone_id=milestone_id, work_order_id=work_order_id)
    _add_task(db_path, work_order_id=work_order_id, project_id=project_id, title="T1", desc="do it")
    seen: dict = {}

    def _facts(**kwargs):
        seen.update(kwargs)
        return {}

    planning = tmp_path / "my-planning-root"
    with (
        _patch_db(db_path),
        patch("core.gates.deterministic_evidence.deterministic_facts", side_effect=_facts),
        patch(
            "core.work_orders.verify_graders._run_graders_parallel",
            return_value={
                "completion": {"passed": True, "completion_score": 1.0, "gaps": []},
                "correctness": {"correctness_passed": True, "correctness_score": 1.0},
                "quality": {"quality_passed": True, "quality_score": 1.0},
            },
        ),
    ):
        verify_work_order(
            work_order_id=work_order_id,
            source_root=REPO_ROOT,
            dream_studio_home=tmp_path,
            planning_root=planning,
        )
    assert seen.get("planning_root") == planning, seen
