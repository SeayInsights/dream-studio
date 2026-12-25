"""Integration test for workflows/hotfix.yaml — DAG structure and state transitions."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.config.catalog import content_root  # noqa: E402
from control.execution.workflow.validate import parse_workflow, validate  # noqa: E402

PLUGIN_ROOT = Path(__file__).resolve().parents[2]


def _hotfix_yaml() -> Path:
    catalog = content_root(PLUGIN_ROOT)
    path = catalog / "canonical/workflows/hotfix.yaml" if catalog else None
    if path is None or not path.is_file():
        pytest.skip("hotfix template is in the optional catalog")
    return path


def test_hotfix_yaml_parses():
    wf = parse_workflow(str(_hotfix_yaml()))
    assert wf["name"] == "hotfix"
    assert len(wf["nodes"]) >= 3


def test_hotfix_node_ids():
    wf = parse_workflow(str(_hotfix_yaml()))
    ids = [n["id"] for n in wf["nodes"]]
    assert "debug" in ids
    assert "build" in ids
    assert "verify" in ids


def test_hotfix_dependency_order():
    wf = parse_workflow(str(_hotfix_yaml()))
    nodes_by_id = {n["id"]: n for n in wf["nodes"]}
    build = nodes_by_id.get("build", {})
    assert "debug" in build.get("depends_on", [])


def test_hotfix_build_depends_on_debug():
    wf = parse_workflow(str(_hotfix_yaml()))
    nodes_by_id = {n["id"]: n for n in wf["nodes"]}
    verify = nodes_by_id.get("verify", {})
    depends = verify.get("depends_on", [])
    assert "build" in depends


def test_hotfix_validates_clean_with_catalog(tmp_path, monkeypatch):
    source_yaml = _hotfix_yaml()
    catalog = tmp_path / "catalog"
    skills = catalog / "canonical" / "skills"
    for name in ("debug", "build", "verify", "ship"):
        skill_dir = skills / name
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(f"# {name}\n", encoding="utf-8")
    (catalog / "packs.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("DREAM_STUDIO_CATALOG_ROOT", str(catalog))
    wf = parse_workflow(str(source_yaml))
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
