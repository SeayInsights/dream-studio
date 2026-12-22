"""Integration test for workflows/hotfix.yaml — DAG structure and state transitions."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from control.execution.workflow.validate import parse_workflow, validate  # noqa: E402

HOTFIX_YAML = Path(__file__).resolve().parents[2] / "canonical" / "workflows" / "hotfix.yaml"
PLUGIN_ROOT = Path(__file__).resolve().parents[2]


def test_hotfix_yaml_parses():
    wf = parse_workflow(str(HOTFIX_YAML))
    assert wf["name"] == "hotfix"
    assert len(wf["nodes"]) >= 3


def test_hotfix_node_ids():
    wf = parse_workflow(str(HOTFIX_YAML))
    ids = [n["id"] for n in wf["nodes"]]
    assert "debug" in ids
    assert "build" in ids
    assert "verify" in ids


def test_hotfix_dependency_order():
    wf = parse_workflow(str(HOTFIX_YAML))
    nodes_by_id = {n["id"]: n for n in wf["nodes"]}
    build = nodes_by_id.get("build", {})
    assert "debug" in build.get("depends_on", [])


def test_hotfix_build_depends_on_debug():
    wf = parse_workflow(str(HOTFIX_YAML))
    nodes_by_id = {n["id"]: n for n in wf["nodes"]}
    verify = nodes_by_id.get("verify", {})
    depends = verify.get("depends_on", [])
    assert "build" in depends


def test_hotfix_validates_clean_with_catalog(tmp_path, monkeypatch):
    catalog = tmp_path / "catalog"
    skills = catalog / "canonical" / "skills"
    for name in ("debug", "build", "verify", "ship"):
        skill_dir = skills / name
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(f"# {name}\n", encoding="utf-8")
    (catalog / "packs.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("DREAM_STUDIO_CATALOG_ROOT", str(catalog))
    wf = parse_workflow(str(HOTFIX_YAML))
    errors = validate(wf, PLUGIN_ROOT)
    assert errors == [], f"Validation errors: {errors}"


def test_validate_catches_missing_node_id():
    wf = {"nodes": [{"skill": "build"}], "gates": {}}
    errors = validate(wf, PLUGIN_ROOT)
    assert any("missing 'id'" in e for e in errors)


def test_validate_catches_duplicate_node_id():
    wf = {"nodes": [{"id": "a", "skill": "build"}, {"id": "a", "skill": "build"}], "gates": {}}
    errors = validate(wf, PLUGIN_ROOT)
    assert any("Duplicate" in e for e in errors)


def test_validate_catches_missing_dependency():
    wf = {"nodes": [{"id": "a", "skill": "build", "depends_on": ["nonexistent"]}], "gates": {}}
    errors = validate(wf, PLUGIN_ROOT)
    assert any("nonexistent" in e for e in errors)


def test_validate_catches_cycle():
    wf = {
        "nodes": [
            {"id": "a", "skill": "build", "depends_on": ["b"]},
            {"id": "b", "skill": "build", "depends_on": ["a"]},
        ],
        "gates": {},
    }
    errors = validate(wf, PLUGIN_ROOT)
    assert any("Cycle" in e for e in errors)
