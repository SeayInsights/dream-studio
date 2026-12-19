from __future__ import annotations

from pathlib import Path

import pytest

from control.analysis.bugs import _store_bugs, analyze_bugs
from control.analysis.engine import analyze_project
from control.analysis.research import research_stack
from control.analysis.synthesis import _generate_prd_content


def test_unimplemented_analysis_modes_fail_before_registering_a_project(tmp_path: Path):
    with pytest.raises(ValueError, match="only 'full' is supported"):
        analyze_project(tmp_path, run_type="incremental")
    with pytest.raises(ValueError, match="only 'full' is supported"):
        analyze_project(tmp_path, run_type="targeted")


def test_stack_guidance_does_not_claim_fresh_research():
    report = research_stack({"framework": "Next.js"}, {})
    assert report["status"] == "not_researched"
    assert report["source"] == "none"
    assert report["verified_at"] is None
    assert report["best_practices"] == []
    assert "No current sources" in report["research_notes"]


def test_prd_distinguishes_empty_completed_scan_from_missing_scan():
    project = {"project_name": "Example"}
    completed = _generate_prd_content("project-1", project, {}, None, None, {"bugs": []})
    missing = _generate_prd_content("project-1", project, {}, None, None, None)
    assert "Automated bug scan completed" in completed
    assert "0 reported findings" in completed
    assert "Bug Detection: Complete" in completed
    assert "Automated bug analysis was not run" not in completed
    assert "Automated bug analysis was not run" in missing
    assert "Bug Detection: Not run" in missing


def test_prd_exposes_unresearched_status():
    content = _generate_prd_content(
        "project-1",
        {"project_name": "Example"},
        {},
        research_stack({}, {}),
        None,
        {"bugs": []},
    )
    assert "Research Phase: Not researched; no current sources consulted" in content


def test_a_todo_comment_is_not_reported_as_a_bug(tmp_path: Path, monkeypatch):
    (tmp_path / "sample.py").write_text("# TODO: revisit naming\nx = 1\n", encoding="utf-8")
    monkeypatch.setattr("control.analysis.bugs._store_bugs", lambda *a, **k: None)
    report = analyze_bugs(tmp_path, {}, {}, project_id="project-other")
    assert report["bugs"] == []
    assert report["low_count"] == 0


def test_a_finding_is_attributed_to_the_analyzed_project(monkeypatch):
    from core.telemetry import emitters

    seen = []
    monkeypatch.setattr(emitters, "emit_security_finding", lambda **kw: seen.append(kw))
    _store_bugs(
        [
            {
                "file": "sample.py",
                "line": 2,
                "pattern": "bare_except",
                "type": "logic_error",
                "issue": "Bare except",
            }
        ],
        project_id="project-other",
    )
    assert len(seen) == 1
    assert seen[0]["context"].project_id == "project-other"
