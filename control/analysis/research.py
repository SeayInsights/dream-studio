"""Describe the research state of a project analysis honestly.

Project analysis has no live research provider or cited source collection. A bundled
stack advice table previously looked like fresh compatibility research and could become
outdated without any signal. Keep the response shape for synthesis, but mark the gap.
"""

from __future__ import annotations

from typing import Any


def research_stack(stack: dict[str, Any], project_data: dict[str, Any]) -> dict[str, Any]:
    """Return an explicit unresearched state for the detected stack."""
    detected = project_data.get("detected_stack") or stack.get("framework") or "unknown"
    stack_name = str(detected).strip() or "unknown"
    return {
        "stack_name": stack_name,
        "status": "not_researched",
        "source": "none",
        "verified_at": None,
        "compatibility": {"deployment": [], "databases": [], "caching": []},
        "best_practices": [],
        "common_issues": [],
        "recommended_tools": [],
        "research_notes": (
            "No current sources were consulted. Request a sourced research pass before "
            "using stack compatibility or best-practice claims for a decision."
        ),
    }
