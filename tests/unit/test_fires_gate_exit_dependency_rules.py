"""dependency_rules gates: each rule's main() returns 1 on a planted violation.

Gates covered, each by its OWN test so a mutant disabling one rule cannot hide behind another:

* rule1-adapters-no-authority   (rule1_adapters_no_authority)
* rule2-projections-readonly    (rule2_projections_readonly)
* rule3-cli-business-state-writer (rule3_cli_business_state_writer), advisory in the manifest
* rule4-ingestor-sole-event-writer (rule4_ingestor_sole_event_writer)

The existing tests call ``check_ruleN()``; the push reads ``main(["ruleN"])``. Each test points
``REPO_ROOT`` at a temporary tree holding the violation and asserts the exit status. The rule3
gate is advisory by manifest tier, so its last test runs the manifest's own gate through the
pre-push runner and asserts the result is a failed advisory gate that does not block the push.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from core.gates import dependency_rules, pre_push


def _plant(root: Path, rel: str, line: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(line + "\n", encoding="utf-8")


def test_a_runtime_hook_inserting_into_a_business_table_makes_rule1_return_1(
    tmp_path, monkeypatch, capsys
):
    _plant(
        tmp_path,
        "runtime/hooks/on_planted.py",
        'db.execute("INSERT INTO business_work_orders (id) VALUES (?)", (wid,))',
    )
    monkeypatch.setattr(dependency_rules, "REPO_ROOT", tmp_path)

    assert dependency_rules.main(["rule1"]) == 1

    assert "rule1-adapters-no-authority: VIOLATIONS FOUND" in capsys.readouterr().out


def test_a_projection_route_inserting_into_a_raw_table_makes_rule2_return_1(
    tmp_path, monkeypatch, capsys
):
    _plant(
        tmp_path,
        "projections/api/routes/planted_route.py",
        'db.execute("INSERT INTO raw_sessions (session_id) VALUES (?)", (sid,))',
    )
    monkeypatch.setattr(dependency_rules, "REPO_ROOT", tmp_path)

    assert dependency_rules.main(["rule2"]) == 1

    assert "rule2-projections-readonly: VIOLATIONS FOUND" in capsys.readouterr().out


def test_a_route_handler_updating_a_business_table_makes_rule3_return_1(
    tmp_path, monkeypatch, capsys
):
    _plant(
        tmp_path,
        "projections/api/routes/planted_route.py",
        'db.execute("UPDATE business_tasks SET status=? WHERE id=?", (s, tid))',
    )
    monkeypatch.setattr(dependency_rules, "REPO_ROOT", tmp_path)

    assert dependency_rules.main(["rule3"]) == 1

    assert "rule3-cli-business-state-writer: VIOLATIONS FOUND" in capsys.readouterr().out


def test_a_module_inserting_into_the_canonical_events_view_makes_rule4_return_1(
    tmp_path, monkeypatch, capsys
):
    _plant(
        tmp_path,
        "core/planted_module.py",
        'db.execute("INSERT INTO canonical_events VALUES (?,?,?,?)", (e, t, ts, p))',
    )
    monkeypatch.setattr(dependency_rules, "REPO_ROOT", tmp_path)

    assert dependency_rules.main(["rule4"]) == 1

    assert "rule4-ingestor-sole-event-writer: VIOLATIONS FOUND" in capsys.readouterr().out


def test_a_route_handler_writing_business_state_is_a_failed_advisory_gate_that_does_not_block(
    tmp_path, monkeypatch
):
    """The manifest's rule3 gate, run as the pre-push runner runs it, on a violating tree."""
    gate = next(
        g for g in pre_push.load_manifest()["gates"] if g["id"] == "rule3-cli-business-state-writer"
    )
    assert gate["tier"] == "advisory"
    manifest = tmp_path / "pre-push.yaml"
    manifest.write_text(yaml.safe_dump({"gates": [gate]}), encoding="utf-8")

    tree = tmp_path / "tree"
    _plant(
        tree,
        "projections/api/routes/planted_route.py",
        'db.execute("DELETE FROM business_tasks WHERE id=?", (tid,))',
    )
    monkeypatch.setattr(dependency_rules, "REPO_ROOT", tree)

    report = pre_push.run_pre_push_gates(
        manifest_path=manifest, repo_root=pre_push.REPO_ROOT, emit_events=False
    )

    [result] = report.gates
    assert result.gate_id == "rule3-cli-business-state-writer"
    assert result.exit_code == 1
    assert result.passed is False
    assert result.is_advisory
    assert report.advisory_warnings == [result]
    assert report.failed_gates == []
    assert report.overall_passed is True
