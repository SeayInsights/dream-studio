"""Integration test for workflows/idea-to-pr.yaml — DAG structure and state transitions."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.config.catalog import content_root  # noqa: E402
from control.execution.workflow.validate import parse_workflow  # noqa: E402


def _idea_to_pr_yaml() -> Path:
    catalog = content_root(Path(__file__).resolve().parents[2])
    path = catalog / "canonical/workflows/idea-to-pr.yaml" if catalog else None
    if path is None or not path.is_file():
        pytest.skip("idea-to-pr template is in the optional catalog")
    return path


def test_idea_to_pr_yaml_parses():
    wf = parse_workflow(str(_idea_to_pr_yaml()))
    assert wf["name"] == "idea-to-pr"
    assert len(wf["nodes"]) >= 4


def test_idea_to_pr_node_ids():
    wf = parse_workflow(str(_idea_to_pr_yaml()))
    ids = [n["id"] for n in wf["nodes"]]
    assert "think" in ids
    assert "plan" in ids
    assert "build" in ids
    assert "verify" in ids


def test_idea_to_pr_think_has_gate():
    wf = parse_workflow(str(_idea_to_pr_yaml()))
    nodes_by_id = {n["id"]: n for n in wf["nodes"]}
    think = nodes_by_id.get("think", {})
    assert "gate" in think


def test_idea_to_pr_parallel_review_nodes():
    wf = parse_workflow(str(_idea_to_pr_yaml()))
    ids = [n["id"] for n in wf["nodes"]]
    review_nodes = [nid for nid in ids if "review" in nid]
    assert len(review_nodes) >= 2, "Expected multiple parallel review nodes"


def test_idea_to_pr_gates_defined():
    wf = parse_workflow(str(_idea_to_pr_yaml()))
    assert "director-approval" in wf["gates"]
    assert "evidence-required" in wf["gates"]
