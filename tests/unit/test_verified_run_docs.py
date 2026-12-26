"""Guards for docs/verified-runs: the provider capability map may not state a capability it cannot source.

The map is the evidence the verified-run engine's coverage gaps are computed from, so a row with no source, no date
or an invented status is a claim nothing backs. The checker below parses the map's table and returns problems;
the tests run it on the real document and on mutated copies, so the guard is shown to fail when it should.
"""

from __future__ import annotations

import re
from pathlib import Path

DOCS = Path(__file__).resolve().parents[2] / "docs" / "verified-runs"
CAPABILITY_MAP = DOCS / "provider-capability-map.md"
BOUNDARY = DOCS / "threat-and-control-boundary.md"

PROVIDERS = {"Claude Code", "Codex"}
STATUSES = {"verified-by-run", "verified-by-schema", "verified-by-help", "reported", "unverified"}
HEADER = ["Capability", "Provider", "Finding", "Status", "Source", "Evidence date"]
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def capability_rows(text: str) -> list[list[str]]:
    """The cells of each data row of the capabilities table, empty cells kept."""
    rows: list[list[str]] = []
    in_table = False
    for line in text.splitlines():
        if not line.startswith("|"):
            in_table = False if in_table and rows else in_table
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if cells == HEADER:
            in_table = True
            continue
        if in_table and not set("".join(cells)) <= set("-: "):
            rows.append(cells)
    return rows


def check_capability_map(text: str) -> list[str]:
    """Every way a row can state something the map cannot back, as a list of problems."""
    problems: list[str] = []
    rows = capability_rows(text)
    if not rows:
        return ["no capability rows found"]
    seen: dict[str, set[str]] = {}
    for cells in rows:
        label = cells[0] if cells else "?"
        if len(cells) != len(HEADER):
            problems.append(f"{label}: {len(cells)} cells, expected {len(HEADER)}")
            continue
        capability, provider, finding, status, source, date = cells
        who = f"{capability} / {provider}"
        if provider not in PROVIDERS:
            problems.append(f"{who}: unknown provider")
        if not finding:
            problems.append(f"{who}: no finding")
        if status not in STATUSES:
            problems.append(f"{who}: status {status!r} is not one of {sorted(STATUSES)}")
        if not source:
            problems.append(f"{who}: no source")
        elif status != "unverified" and source.lower().startswith("none"):
            problems.append(f"{who}: status {status} with no source")
        if not ISO_DATE.match(date):
            problems.append(f"{who}: evidence date {date!r} is not YYYY-MM-DD")
        seen.setdefault(capability, set()).add(provider)
    for capability, providers in seen.items():
        for missing in sorted(PROVIDERS - providers):
            problems.append(f"{capability}: no row for {missing}")
    return problems


def test_capability_map_has_no_unsourced_row():
    assert check_capability_map(CAPABILITY_MAP.read_text(encoding="utf-8")) == []


def test_capability_map_covers_both_providers_for_every_capability():
    rows = capability_rows(CAPABILITY_MAP.read_text(encoding="utf-8"))
    assert len(rows) >= 20
    assert {r[1] for r in rows} == PROVIDERS


def _first_row_where(text: str, status: str) -> str:
    """A line of the capabilities table (not of the status legend, which also names each status)."""
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if line.startswith("|") and len(cells) == len(HEADER) and cells[3] == status:
            return line
    raise AssertionError(f"no capability row with status {status}")


def test_capability_map_guard_catches_a_row_with_its_source_removed():
    text = CAPABILITY_MAP.read_text(encoding="utf-8")
    row = _first_row_where(text, "verified-by-run")
    cells = row.strip().strip("|").split("|")
    cells[4] = " "
    mutated = text.replace(row, "|" + "|".join(cells) + "|")
    assert any("no source" in p for p in check_capability_map(mutated))


def test_capability_map_guard_catches_a_verified_status_with_source_none():
    text = CAPABILITY_MAP.read_text(encoding="utf-8")
    row = _first_row_where(text, "verified-by-help")
    cells = row.strip().strip("|").split("|")
    cells[4] = " none "
    mutated = text.replace(row, "|" + "|".join(cells) + "|")
    assert any("status verified-by-help with no source" in p for p in check_capability_map(mutated))


def test_capability_map_guard_catches_a_missing_or_malformed_date():
    text = CAPABILITY_MAP.read_text(encoding="utf-8")
    row = _first_row_where(text, "reported")
    cells = row.strip().strip("|").split("|")
    cells[5] = " last week "
    mutated = text.replace(row, "|" + "|".join(cells) + "|")
    assert any("is not YYYY-MM-DD" in p for p in check_capability_map(mutated))


def test_capability_map_guard_catches_an_invented_status():
    text = CAPABILITY_MAP.read_text(encoding="utf-8")
    row = _first_row_where(text, "verified-by-schema")
    mutated = text.replace(row, row.replace("| verified-by-schema |", "| probably-true |"))
    assert any("probably-true" in p for p in check_capability_map(mutated))


def test_capability_map_guard_catches_a_capability_missing_for_one_provider():
    text = CAPABILITY_MAP.read_text(encoding="utf-8")
    row = _first_row_where(text, "unverified")
    assert any("no row for" in p for p in check_capability_map(text.replace(row + "\n", "")))


def test_capability_map_guard_catches_a_row_that_is_not_in_the_table_shape():
    text = CAPABILITY_MAP.read_text(encoding="utf-8")
    row = _first_row_where(text, "reported")
    assert any(
        "cells, expected" in p for p in check_capability_map(text.replace(row, row + " extra |"))
    )


def test_boundary_states_that_the_artifact_check_is_not_action_capture():
    text = BOUNDARY.read_text(encoding="utf-8")
    assert "does not claim complete tool-action capture" in text
    assert "Where the wrapper is blind" in text


def test_the_research_gate_plan_says_a_matching_quote_is_provenance_and_not_truth_and_that_nothing_is_built():
    text = (DOCS / "research-gate-plan.md").read_text(encoding="utf-8")
    assert "establishes **provenance**" in text
    assert "does not\nestablish that the statement is true" in text
    assert "Nothing here is implemented" in text
    assert "never gives a pass" not in text and "none gives a pass" in text


def test_every_flag_the_user_guide_shows_exists_on_the_command():
    import argparse

    from interfaces.cli.commands import verified_run

    parser = argparse.ArgumentParser()
    verified_run.register(parser.add_subparsers(dest="command"))
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    verb = next(
        a for a in sub.choices["verified-run"]._actions if isinstance(a, argparse._SubParsersAction)
    )
    known = {opt for p in verb.choices.values() for a in p._actions for opt in a.option_strings}
    guide = (DOCS / "user-guide.md").read_text(encoding="utf-8")
    examples = "\n".join(re.findall(r"```\n(.*?)```", guide, flags=re.S))
    shown = set(re.findall(r"(?<![\w-])(--[a-z][a-z-]+)", examples))
    assert shown and shown <= known, sorted(shown - known)
    assert {"--check", "--max-attempts", "--request", "--repo"} <= shown
    prose = set(re.findall(r"`(--[a-z][a-z-]+)`", guide)) - {"--setting-sources"}
    assert prose <= known, sorted(prose - known)
