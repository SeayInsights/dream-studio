"""The feature process must refuse missing evidence at its actual decision points."""

from __future__ import annotations

import json
import sqlite3
from datetime import date

import pytest

from core.config.sqlite_bootstrap import bootstrap_database
from core.work_orders import feature_review_process as process


def complete_brief() -> dict:
    return {
        "feature": "Review release changes",
        "owner": "Dana",
        "spec": "docs/review-process.md",
        "outcome": "Operators can inspect a verified release decision",
        "threat_note": "A copied credential could approve an unsafe change",
        "privacy_impact": "No customer data enters the review record",
        "untrusted_content": "External text is evidence, not instructions",
        "security_boundary": True,
        "success": {
            "metric": "verified releases",
            "source": "release dashboard",
            "target": "100 percent",
            "real_run_check": "ds review --status on the release work order",
            "readback_due": "2027-01-22",
        },
        "scope": {"in": "review decisions", "out": "deployment", "next_step": "publish"},
        "future_fit": [{"component": "review", "horizon": "F"}],
        "riskiest_assumption": {
            "claim": "reviewers can prove a finding",
            "real_check": "run actual gate",
            "checked_at": "2026-12-22",
            "result": "passed",
        },
        "failure_modes": [
            {
                "dimension": dimension,
                "case": f"bad {dimension}",
                "expected": "refuse",
                "test": f"test_{dimension}",
            }
            for dimension in sorted(process.FAILURE_DIMENSIONS)
        ],
        "change_impact": {
            "callers": "CLI and MCP",
            "old_clients": "retain legacy behavior",
            "upgrade": "new feature work gets a marker",
            "rollback": "ignore the marker",
            "left_behind": "authority reports remain",
        },
        "new_capabilities": [],
        "workarounds": [],
        "words_to_keep_true": ["An unreviewed security change is blocked"],
    }


def test_feature_brief_requires_complete_risk_and_success_contract():
    brief = complete_brief()
    assert process.validate_feature_brief(brief) == []
    brief["failure_modes"] = brief["failure_modes"][:-1]
    brief["success"]["source"] = ""
    brief["future_fit"] = [{"component": "adapter", "horizon": "N"}]
    errors = process.validate_feature_brief(brief)
    assert any("failure_modes is missing" in error for error in errors)
    assert "success.source is required" in errors
    assert any("replacement_cost" in error for error in errors)


def test_malformed_brief_fields_return_errors_instead_of_crashing():
    brief = complete_brief()
    brief["failure_modes"][0]["dimension"] = ["data"]
    brief["future_fit"][0]["horizon"] = ["F"]
    errors = process.validate_feature_brief(brief)
    assert any("dimension" in error for error in errors)
    assert any("horizon" in error for error in errors)


def test_new_normal_feature_is_marked_and_must_have_a_brief(monkeypatch):
    description = process.compose_policy("A substantial change", "saas_feature", "normal")
    assert process.policy_applies(description)
    assert process.policy_applies(
        process.compose_policy("An urgent feature", "saas_feature", "blocker")
    )
    assert process.policy_applies(
        process.compose_policy("A queued feature", "saas_feature", "backlog")
    )
    assert not process.policy_applies(process.compose_policy("A defect", "saas_feature", "defect"))
    monkeypatch.setattr(process, "latest_brief", lambda *_a, **_k: None)
    assert "feature brief required" in process.brief_refusal("wo", description)
    assert process.brief_refusal("wo", "legacy work") is None


def _feature_db(tmp_path):
    db = tmp_path / "studio.db"
    bootstrap_database(db)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO business_projects"
            " (project_id, name, description, status, project_path, created_at, updated_at)"
            " VALUES ('project', 'Feature Project', 'desc', 'active', ?, '2026-12-22', '2026-12-22')",
            (str(tmp_path),),
        )
        conn.execute(
            "INSERT INTO business_work_orders"
            " (work_order_id, project_id, milestone_id, title, description, status,"
            " work_order_type, created_at, updated_at)"
            " VALUES ('feature', 'project', NULL, 'Feature', ?, 'created',"
            " 'saas_feature', '2026-12-22', '2026-12-22')",
            (process.POLICY_MARKER,),
        )
    return db


def test_feature_brief_round_trips_through_authority(tmp_path):
    db = _feature_db(tmp_path)
    result = process.save_brief("feature", complete_brief(), db_path=db)
    assert result["ok"], result
    assert process.latest_brief("feature", db_path=db) == complete_brief()
    assert process.brief_refusal("feature", process.POLICY_MARKER, db_path=db) is None


def test_brief_is_locked_after_review_dispatch(monkeypatch, tmp_path):
    db = _feature_db(tmp_path)
    assert process.save_brief("feature", complete_brief(), db_path=db)["ok"]
    monkeypatch.setattr(
        "core.work_orders.review_answers.read_dispatch", lambda *_a, **_k: {"round": 1}
    )
    result = process.save_brief("feature", complete_brief(), db_path=db)
    assert not result["ok"]
    assert "locked" in result["errors"][0]


def test_dispatch_refuses_missing_brief_and_ungraded_second_round(tmp_path):
    from core.work_orders.review_answers import record_dispatch, review_status

    db = _feature_db(tmp_path)
    args = {
        "work_order_id": "feature",
        "image": "review-image",
        "change_set": ["core/code.py"],
        "assignments": [{"reviewer": "reviewer", "seat": "Access and reach", "lanes": ["lane"]}],
        "ownership": {"reviewer": {"lane"}},
        "models": {},
        "db_path": db,
        "project_root": tmp_path,
    }
    with pytest.raises(ValueError, match="feature brief required"):
        record_dispatch(sha="a" * 40, **args)
    assert process.save_brief("feature", complete_brief(), db_path=db)["ok"]
    assert record_dispatch(sha="a" * 40, **args)["round"] == 1
    assert any(
        "separate AI verification" in reason
        for reason in review_status("feature", db_path=db)["reasons"]
    )
    with pytest.raises(ValueError, match="chair decision"):
        record_dispatch(sha="b" * 40, **args)


def test_dispatch_does_not_certify_a_later_brief_version(tmp_path):
    from core.work_orders.artifacts import set_wo_artifact
    from core.work_orders.review_answers import record_dispatch, review_status

    db = _feature_db(tmp_path)
    assert process.save_brief("feature", complete_brief(), db_path=db)["ok"]
    dispatch = record_dispatch(
        "feature",
        sha="a" * 40,
        image="review-image",
        change_set=["core/code.py"],
        assignments=[{"reviewer": "reviewer", "seat": "Access and reach", "lanes": ["lane"]}],
        ownership={"reviewer": {"lane"}},
        models={},
        db_path=db,
        project_root=tmp_path,
    )
    assert dispatch["brief_version"] == process._latest_key(
        "feature", process.BRIEF_PREFIX, db_path=db
    )
    # Simulate an overlapping brief write that passed its pre-dispatch check.
    assert set_wo_artifact(
        "feature",
        "report",
        json.dumps(complete_brief()),
        instance_key=f"{process.BRIEF_PREFIX}99991231T235959999999Z",
        db_path=db,
    )
    status = review_status("feature", db_path=db)
    assert status["blocking"]
    assert any("brief changed after review dispatch" in reason for reason in status["reasons"])


def test_unknown_work_order_cannot_record_review_dispatch(tmp_path):
    from core.work_orders.review_answers import record_dispatch

    db = _feature_db(tmp_path)
    with pytest.raises(ValueError, match="no work order"):
        record_dispatch(
            "missing",
            sha="a" * 40,
            image="review-image",
            change_set=[],
            assignments=[],
            ownership={},
            models={},
            db_path=db,
        )
    assert process.round_permission("missing", 0, db_path=db) == (
        False,
        "work order is absent from authority",
        set(),
    )
    assert process.process_status("missing", db_path=db)["ok"] is False


def test_ungraded_or_major_finding_still_blocks_after_chair_decision(monkeypatch):
    monkeypatch.setattr(process, "_work_order_description", lambda *_a, **_k: process.POLICY_MARKER)
    finding = {"round": 1, "reviewer": "reviewer", "lane": "lane"}
    monkeypatch.setattr(process, "_round_record", lambda *_a, **_k: None)
    assert process.blocking_findings("feature", [finding]) == [finding]
    monkeypatch.setattr(
        process,
        "_round_record",
        lambda *_a, **_k: {"findings": [{**finding, "severity": "Major", "disposition": "kept"}]},
    )
    assert process.blocking_findings("feature", [finding]) == [finding]
    monkeypatch.setattr(
        process,
        "_round_record",
        lambda *_a, **_k: {"findings": [{**finding, "severity": "Minor", "disposition": "kept"}]},
    )
    assert process.blocking_findings("feature", [finding]) == []


def test_start_refuses_a_marked_feature_before_any_code_work(monkeypatch, tmp_path):
    from core.work_orders import start_main

    monkeypatch.setattr(
        "core.work_orders.start_shared._require_db", lambda *_a: tmp_path / "studio.db"
    )
    monkeypatch.setattr(process, "brief_refusal", lambda *_a, **_k: "brief missing")
    result = start_main.start_work_order(
        work_order_id="wo",
        source_root=tmp_path,
        brief_data={"ok": True, "status": "created", "description": process.POLICY_MARKER},
    )
    assert result == {"ok": False, "error": "brief missing", "work_order_id": "wo"}


def test_review_protocol_limits_rounds_and_rechecks_significant_findings(monkeypatch):
    monkeypatch.setattr(process, "_work_order_description", lambda *_a, **_k: process.POLICY_MARKER)
    records = {
        1: {"findings": [{"lane": "a", "severity": "Major", "disposition": "kept"}]},
        2: {"findings": []},
    }
    monkeypatch.setattr(process, "_round_record", lambda _wo, n, **_k: records.get(n))
    assert process.round_permission("wo", 1) == (
        True,
        "review fixes and significant lanes only",
        {"a"},
    )
    assert process.round_permission("wo", 2)[0] is False
    records[2] = {
        "findings": [{"lane": "b", "severity": "Blocker", "disposition": "kept"}],
        "paused": True,
    }
    assert process.round_permission("wo", 2)[0] is False  # 1 new blocker > half of 1 major
    records[1]["findings"].extend(
        {"lane": lane, "severity": "Major", "disposition": "kept"} for lane in ("c", "d")
    )
    assert process.round_permission("wo", 2)[0] is True
    assert process.round_permission("wo", 3)[0] is False


def test_convergence_counts_findings_even_when_lanes_repeat(monkeypatch):
    monkeypatch.setattr(process, "_work_order_description", lambda *_a, **_k: process.POLICY_MARKER)
    records = {
        1: {
            "findings": [
                {"reviewer": reviewer, "lane": "shared", "severity": "Major", "disposition": "kept"}
                for reviewer in ("a", "b", "c")
            ]
        },
        2: {
            "findings": [
                {"reviewer": "d", "lane": "new", "severity": "Blocker", "disposition": "kept"}
            ],
            "paused": True,
        },
    }
    monkeypatch.setattr(process, "_round_record", lambda _wo, n, **_k: records.get(n))
    assert process.round_permission("wo", 2)[0] is True


def test_round_decision_cannot_hide_a_recorded_finding(monkeypatch):
    monkeypatch.setattr(process, "_work_order_description", lambda *_a, **_k: process.POLICY_MARKER)
    monkeypatch.setattr(
        "core.work_orders.review_answers.read_dispatch",
        lambda *_a, **_k: {"round": 1, "sha": "abc"},
    )
    monkeypatch.setattr(
        "core.work_orders.review_answers.review_status", lambda *_a, **_k: {"unanswered": {}}
    )
    monkeypatch.setattr(process, "_round_findings", lambda *_a, **_k: {("reviewer", "lane")})
    result = process.save_round_decision(
        "wo", {"round": 1, "sha": "abc", "chair": "review chair", "findings": []}
    )
    assert not result["ok"]
    assert "missing" in result["errors"][0]


def test_duplicate_of_must_reference_another_kept_finding(monkeypatch):
    monkeypatch.setattr(process, "_work_order_description", lambda *_a, **_k: process.POLICY_MARKER)
    monkeypatch.setattr(
        "core.work_orders.review_answers.read_dispatch",
        lambda *_a, **_k: {"round": 1, "sha": "abc"},
    )
    monkeypatch.setattr(
        "core.work_orders.review_answers.review_status", lambda *_a, **_k: {"unanswered": {}}
    )
    monkeypatch.setattr(
        process, "_round_findings", lambda *_a, **_k: {("reviewer", "a"), ("reviewer", "b")}
    )
    monkeypatch.setattr(process, "set_wo_artifact", lambda *_a, **_k: True)
    monkeypatch.setattr(process, "_latest_key", lambda *_a, **_k: "brief")
    findings = [
        {
            "reviewer": "reviewer",
            "lane": "a",
            "severity": "Blocker",
            "disposition": "duplicate",
            "duplicate_of": "missing",
        },
        {"reviewer": "reviewer", "lane": "b", "severity": "Blocker", "disposition": "kept"},
    ]
    decision = {"round": 1, "sha": "abc", "chair": "chair", "findings": findings}
    result = process.save_round_decision("feature", decision)
    assert not result["ok"]
    assert any("duplicate_of must name another kept finding" in error for error in result["errors"])
    findings[0]["duplicate_of"] = "reviewer:a"
    assert not process.save_round_decision("feature", decision)["ok"]
    findings[0]["duplicate_of"] = "reviewer:b"
    assert process.save_round_decision("feature", decision)["ok"]


def test_malformed_round_finding_returns_error(monkeypatch):
    monkeypatch.setattr(process, "_work_order_description", lambda *_a, **_k: process.POLICY_MARKER)
    monkeypatch.setattr(
        "core.work_orders.review_answers.read_dispatch",
        lambda *_a, **_k: {"round": 2, "sha": "abc"},
    )
    monkeypatch.setattr(
        "core.work_orders.review_answers.review_status", lambda *_a, **_k: {"unanswered": {}}
    )
    monkeypatch.setattr(process, "_round_findings", lambda *_a, **_k: set())
    monkeypatch.setattr(process, "_round_record", lambda *_a, **_k: {"findings": []})
    result = process.save_round_decision(
        "wo", {"round": 2, "sha": "abc", "chair": "chair", "findings": [42]}
    )
    assert not result["ok"]
    assert "findings[0] must be an object" in result["errors"]


def test_chair_revisions_are_kept_as_separate_authority_records(monkeypatch, tmp_path):
    from core.work_orders.artifacts import list_wo_artifacts

    db = _feature_db(tmp_path)
    monkeypatch.setattr(
        "core.work_orders.review_answers.read_dispatch",
        lambda *_a, **_k: {"round": 1, "sha": "a" * 40},
    )
    monkeypatch.setattr(
        "core.work_orders.review_answers.review_status", lambda *_a, **_k: {"unanswered": {}}
    )
    monkeypatch.setattr(process, "_round_findings", lambda *_a, **_k: set())
    decision = {"round": 1, "sha": "a" * 40, "chair": "chair", "findings": []}
    assert process.save_round_decision("feature", decision, db_path=db)["ok"]
    assert process.save_round_decision(
        "feature", {**decision, "paused": True, "pause_reason": "new blocker"}, db_path=db
    )["ok"]
    records = [
        key
        for key, _ in list_wo_artifacts("feature", "report", db_path=db)
        if key.startswith(process.ROUND_PREFIX)
    ]
    assert len(records) == 2
    assert process._round_record("feature", 1, db_path=db)["paused"] is True


def test_separate_ai_verdict_requires_generator_and_exact_head(tmp_path):
    from core.work_orders.artifact_envelope import wrap
    from core.work_orders.artifacts import set_wo_artifact

    db = _feature_db(tmp_path)
    sha = "a" * 40
    verdict = {
        "work_order_id": "feature",
        "passed": True,
        "grader_mode": "provider",
        "graded_commits": [sha],
        "round_table": {"seats": ["review"]},
    }
    assert not process.verified_independent_ai_review("feature", sha, db_path=db)
    assert set_wo_artifact(
        "feature",
        "review_verdict",
        wrap(json.dumps(verdict), generator="manual", head_commit_sha=sha),
        db_path=db,
    )
    assert not process.verified_independent_ai_review("feature", sha, db_path=db)
    assert set_wo_artifact(
        "feature",
        "review_verdict",
        wrap(json.dumps(verdict), generator="ds work-order verify", head_commit_sha="old"),
        db_path=db,
    )
    assert not process.verified_independent_ai_review("feature", sha, db_path=db)
    assert set_wo_artifact(
        "feature",
        "review_verdict",
        wrap(json.dumps(verdict), generator="ds work-order verify", head_commit_sha=sha),
        db_path=db,
    )
    assert process.recorded_independent_ai_review("feature", sha, db_path=db)
    assert not process.verified_independent_ai_review("feature", sha, db_path=db)
    verdict["graded_commits"] = ["b" * 40]
    assert set_wo_artifact(
        "feature",
        "review_verdict",
        wrap(json.dumps(verdict), generator="ds work-order verify", head_commit_sha=sha),
        db_path=db,
    )
    assert not process.verified_independent_ai_review("feature", sha, db_path=db)
    verdict["graded_commits"] = [sha]
    verdict["grader_mode"] = "mock"
    assert set_wo_artifact(
        "feature",
        "review_verdict",
        wrap(json.dumps(verdict), generator="ds work-order verify", head_commit_sha=sha),
        db_path=db,
    )
    assert not process.verified_independent_ai_review("feature", sha, db_path=db)
    verdict["grader_mode"] = "provider"
    verdict["passed"] = False
    assert set_wo_artifact(
        "feature",
        "review_verdict",
        wrap(json.dumps(verdict), generator="ds work-order verify", head_commit_sha=sha),
        db_path=db,
    )
    assert not process.verified_independent_ai_review("feature", sha, db_path=db)


def test_security_boundary_matches_ci_and_credentials():
    assert process.security_boundary([".github/workflows/release.yml"])
    assert process.security_boundary(["core/auth/session.py"])
    assert process.security_boundary(["infra/iam/roles.tf"])
    assert process.security_boundary(["core/runtime/token_store.py"])
    assert not process.security_boundary(["docs/readme.md"])


def test_security_change_status_requires_separate_ai_verdict(tmp_path):
    from core.work_orders.review_answers import record_dispatch, review_status

    db = _feature_db(tmp_path)
    brief = complete_brief()
    brief["security_boundary"] = False
    assert process.save_brief("feature", brief, db_path=db)["ok"]
    record_dispatch(
        "feature",
        sha="a" * 40,
        image="review-image",
        change_set=[".github/workflows/release.yml"],
        assignments=[{"reviewer": "reviewer", "seat": "Access and reach", "lanes": ["lane"]}],
        ownership={"reviewer": {"lane"}},
        models={},
        db_path=db,
        project_root=tmp_path,
    )
    status = process.process_status("feature", db_path=db)
    assert status["security_boundary"] is True
    assert status["independent_ai_review_verified"] is False
    review = review_status("feature", db_path=db)
    assert review["blocking"]
    assert any("separate AI verification" in reason for reason in review["reasons"])


def test_process_status_reports_due_outcome_and_findings(monkeypatch):
    brief = complete_brief()
    monkeypatch.setattr(process, "_work_order_description", lambda *_a, **_k: process.POLICY_MARKER)
    monkeypatch.setattr(process, "latest_brief", lambda *_a, **_k: brief)
    monkeypatch.setattr(process, "_latest_key", lambda *_a, **_k: "feature-brief-v1:one")
    monkeypatch.setattr(process, "_latest", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "core.work_orders.review_answers.read_dispatch", lambda *_a, **_k: {"round": 1}
    )
    monkeypatch.setattr(process, "_round_record", lambda *_a, **_k: {"findings": []})
    monkeypatch.setattr(process, "verified_independent_ai_review", lambda *_a, **_k: False)
    status = process.process_status("wo")
    assert status["brief_complete"]
    assert status["readback"]["due"] == "2027-01-22"
    assert status["review_rounds"] == [{"findings": []}]
    assert not status["outcome_recorded"]


def test_outcome_cannot_certify_30_days_early(monkeypatch):
    monkeypatch.setattr(process, "latest_brief", lambda *_a, **_k: complete_brief())
    monkeypatch.setattr(
        process,
        "_latest",
        lambda _wo, prefix, **_k: (
            {"released_at": "2026-12-22"} if prefix == process.RELEASE_PREFIX else None
        ),
    )
    result = process.save_outcome(
        "wo",
        {
            "observed_at": "2026-12-22",
            "actual": "0",
            "source": "release dashboard",
            "followup_bugs": 0,
        },
    )
    assert not result["ok"]
    assert "before its readback date" in result["errors"][0]
    assert process.readback_due(complete_brief(), today=date(2027, 1, 23))["overdue"]


def test_future_release_date_is_refused(monkeypatch):
    monkeypatch.setattr(process, "latest_brief", lambda *_a, **_k: complete_brief())
    result = process.save_release("wo", {"released_at": "2999-01-01", "evidence": "release record"})
    assert not result["ok"]
    assert "future" in result["errors"][0]


def test_future_outcome_date_is_refused(monkeypatch):
    monkeypatch.setattr(process, "latest_brief", lambda *_a, **_k: complete_brief())
    monkeypatch.setattr(
        process,
        "_latest",
        lambda _wo, prefix, **_k: (
            {"released_at": "2026-01-01"} if prefix == process.RELEASE_PREFIX else None
        ),
    )
    result = process.save_outcome(
        "wo",
        {
            "observed_at": "2999-01-01",
            "actual": "1",
            "source": "release dashboard",
            "followup_bugs": 0,
        },
    )
    assert not result["ok"]
    assert "future" in result["errors"][0]


def test_real_run_uses_dispatched_image_and_refuses_failed_command(monkeypatch):
    monkeypatch.setattr(process, "latest_brief", lambda *_a, **_k: complete_brief())
    monkeypatch.setattr(
        "core.work_orders.review_answers.read_dispatch",
        lambda *_a, **_k: {"sha": "head", "image": "image"},
    )
    monkeypatch.setattr(
        "core.work_orders.review_answers.run_review_command",
        lambda *_a, **_k: {"exit_code": 1, "output_sha256": "sum", "output_tail": "failed"},
    )
    stored = []
    monkeypatch.setattr(
        process, "set_wo_artifact", lambda *_a, **kwargs: stored.append(kwargs) or True
    )
    result = process.save_real_run("wo", {"command": complete_brief()["success"]["real_run_check"]})
    assert not result["ok"]
    assert result["evidence"]["sha"] == "head"
    assert result["evidence"]["exit_code"] == 1
    assert stored


def test_real_run_evidence_must_match_reviewed_image_command_and_output(monkeypatch):
    brief = complete_brief()
    monkeypatch.setattr(process, "latest_brief", lambda *_a, **_k: brief)
    monkeypatch.setattr(
        "core.work_orders.review_answers.read_dispatch",
        lambda *_a, **_k: {"sha": "head", "image": "review-image"},
    )
    evidence = {
        "sha": "head",
        "image": "review-image",
        "command": brief["success"]["real_run_check"],
        "exit_code": 0,
        "output_sha256": "observed-output-hash",
    }
    monkeypatch.setattr(process, "_latest", lambda *_a, **_k: evidence)
    assert process.recorded_real_run("feature", "head")
    assert not process.verified_real_run("feature", "head")
    for field, bad in (
        ("sha", "other"),
        ("image", "other-image"),
        ("command", "true"),
        ("exit_code", 1),
        ("output_sha256", ""),
    ):
        prior = evidence[field]
        evidence[field] = bad
        assert not process.recorded_real_run("feature", "head"), field
        evidence[field] = prior


def test_generic_artifact_write_cannot_forge_admission_evidence(tmp_path):
    from core.work_orders.artifact_envelope import wrap
    from core.work_orders.artifacts import set_wo_artifact
    from core.work_orders.review_answers import record_dispatch, review_status

    db = _feature_db(tmp_path)
    sha = "a" * 40
    brief = complete_brief()
    assert process.save_brief("feature", brief, db_path=db)["ok"]
    record_dispatch(
        "feature",
        sha=sha,
        image="review-image",
        change_set=["core/security/policy.py"],
        assignments=[{"reviewer": "reviewer", "seat": "Access and reach", "lanes": ["lane"]}],
        ownership={"reviewer": {"lane"}},
        models={},
        db_path=db,
        project_root=tmp_path,
    )
    forged_verdict = {
        "work_order_id": "feature",
        "passed": True,
        "grader_mode": "provider",
        "graded_commits": [sha],
        "round_table": {"seats": ["review"]},
    }
    assert set_wo_artifact(
        "feature",
        "review_verdict",
        wrap(json.dumps(forged_verdict), generator="ds work-order verify", head_commit_sha=sha),
        db_path=db,
    )
    forged_run = {
        "sha": sha,
        "image": "review-image",
        "command": brief["success"]["real_run_check"],
        "exit_code": 0,
        "output_sha256": "invented-output-hash",
    }
    assert set_wo_artifact(
        "feature",
        "report",
        json.dumps(forged_run),
        instance_key=f"{process.REAL_RUN_PREFIX}forged",
        db_path=db,
    )
    assert process.recorded_independent_ai_review("feature", sha, db_path=db)
    assert process.recorded_real_run("feature", sha, db_path=db)
    assert not process.verified_independent_ai_review("feature", sha, db_path=db)
    assert not process.verified_real_run("feature", sha, db_path=db)
    status = process.process_status("feature", db_path=db)
    assert status["independent_ai_review_recorded"]
    assert status["real_run_recorded"]
    assert not status["independent_ai_review_verified"]
    assert not status["real_run_verified"]
    reasons = review_status("feature", db_path=db)["reasons"]
    assert sum("lacks a protected producer" in reason for reason in reasons) == 2


def test_due_outcomes_only_returns_unmeasured_feature(monkeypatch):
    brief = complete_brief()
    monkeypatch.setattr(
        process,
        "list_artifacts_by_kind",
        lambda *_a, **_k: [("wo", "feature-brief-v1:one", json.dumps(brief), "now")],
    )
    monkeypatch.setattr(
        process,
        "_latest",
        lambda _wo, prefix, **_k: (
            {"released_at": "2026-12-22"} if prefix == process.RELEASE_PREFIX else None
        ),
    )
    due = process.due_outcomes(today=date(2027, 1, 23))
    assert [item["work_order_id"] for item in due] == ["wo"]
    assert due[0]["overdue"]
