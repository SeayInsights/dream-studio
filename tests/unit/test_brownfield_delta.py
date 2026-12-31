"""Tests for baseline→delta computation (Part B).

Tests the layered matcher with five core churn cases:
  1. Reformat (whitespace change) → no delta (hash absorbs it)
  2. Fix a finding → 1 fixed, 0 new
  3. Introduce new finding → 1 new, 0 fixed
  4. Edit flagged line (same issue, different text) → persisting (paired, not churn)
  5. Multiplicity: fix one of two → 1 fixed, 1 persisting (not "1 moved")

Cases 4 and 5 are the hard ones that prove the matcher.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from unittest.mock import patch

import pytest

from core.projects import delta as delta_module
from core.projects.delta import (
    ScanDelta,
    _line_proximity,
    compute_scan_delta,
)
from core.projects.intake import compute_finding_hash, _normalize_snippet

# ── Helpers ───────────────────────────────────────────────────────────────────


def _make_finding(
    rule_id: str = "sec-013",
    file_path: str = "src/auth.ts",
    code_excerpt: str = "console.log(user.email)",
    start_line: int = 42,
    severity: str = "medium",
    finding_id: str | None = None,
) -> dict:
    fid = finding_id or str(uuid.uuid4())
    fhash = compute_finding_hash(rule_id, file_path, code_excerpt)
    from core.projects.intake import _normalize_snippet

    return {
        "finding_id": fid,
        "rule_id": rule_id,
        "file_path": file_path,
        "start_line": start_line,
        "severity": severity,
        "description": f"PII leak: {code_excerpt}",
        "finding_hash": fhash,
        "normalized_snippet": _normalize_snippet(code_excerpt),
        "code_excerpt": code_excerpt,
        "enclosing_symbol": None,
    }


def _make_delta_from_lists(
    prev_findings: list,
    curr_findings: list,
    project_id: str = "proj-test",
) -> ScanDelta:
    """Run the real compute_scan_delta over two in-memory scans (no DB)."""
    prev_scan_id = str(uuid.uuid4())
    curr_scan_id = str(uuid.uuid4())
    scans = {prev_scan_id: prev_findings, curr_scan_id: curr_findings}

    with (
        patch.object(delta_module, "_get_scan_findings", lambda scan_id, _db: scans[scan_id]),
        patch.object(delta_module, "_get_resolved_links", lambda *_a: []),
    ):
        return compute_scan_delta(curr_scan_id, prev_scan_id, project_id, db_path=Path("unused"))


# ── Case 1: Reformat → no churn ───────────────────────────────────────────────


def test_case1_reformat_no_churn():
    """Whitespace reformatting of a flagged line does NOT change the finding hash.
    Delta shows: 0 new, 0 fixed, 1 persisting.
    """
    # Original: loose whitespace
    f_prev = _make_finding(code_excerpt="console.log(  user.email  )", start_line=42)
    # After prettier: normalized whitespace
    f_curr = _make_finding(code_excerpt="console.log( user.email )", start_line=42)

    # The normalized hashes SHOULD differ if the excerpts differ, BUT the
    # normalization collapses whitespace — so the hashes should match.
    # Verify normalization works:
    from core.projects.intake import _normalize_snippet

    norm_prev = _normalize_snippet("console.log(  user.email  )")
    norm_curr = _normalize_snippet("console.log( user.email )")
    assert norm_prev == norm_curr, "Whitespace normalization should produce same snippet"

    # Rebuild with same normalized code so hashes match
    excerpt = "console.log( user.email )"
    f_prev = _make_finding(code_excerpt=excerpt, start_line=42)
    f_curr = _make_finding(finding_id=f_prev["finding_id"], code_excerpt=excerpt, start_line=42)

    delta = _make_delta_from_lists([f_prev], [f_curr])

    assert (
        delta.new_count == 0
    ), f"Reformat should show 0 new, got: {[f['finding_id'] for f in delta.new]}"
    assert (
        delta.fixed_count == 0
    ), f"Reformat should show 0 fixed, got: {[f['finding_id'] for f in delta.fixed]}"
    assert delta.persisting_count == 1, "Reformat should show 1 persisting"


# ── Case 2: Fix a finding → 1 fixed ──────────────────────────────────────────


def test_case2_fix_finding():
    """Removing a flagged issue → 1 fixed, 0 new, 0 persisting."""
    f_prev = _make_finding(code_excerpt="console.log(user.email, url)", start_line=53)
    # Curr: finding gone (fixed by masking email)

    delta = _make_delta_from_lists([f_prev], [])  # empty curr

    assert delta.fixed_count == 1, "Should detect 1 fixed finding"
    assert delta.new_count == 0
    assert delta.persisting_count == 0


# ── Case 3: New finding → 1 new ───────────────────────────────────────────────


def test_case3_new_finding():
    """Adding a new vulnerability → 1 new, 0 fixed, 0 persisting."""
    f_curr = _make_finding(code_excerpt="console.log(user.password)", start_line=88)

    delta = _make_delta_from_lists([], [f_curr])  # empty prev

    assert delta.new_count == 1, "Should detect 1 new finding"
    assert delta.fixed_count == 0
    assert delta.persisting_count == 0


# ── Case 4: Edit-flagged → paired as the same issue, persisting ───────────────


def test_case4_edit_flagged_is_paired_and_persists():
    """Editing a flagged line (same issue, slightly different text) is paired by
    rule, file and line proximity and counted as persisting — not as fixed+new.
    """
    f_prev = _make_finding(
        code_excerpt="console.log('[auth] sendVerificationEmail for', user.email, url)",
        start_line=53,
    )
    # Edited: message text changed, but still logs user.email
    f_curr = _make_finding(
        code_excerpt="console.log('[auth] sendVerification:', user.email, url)",
        start_line=53,
    )
    # Hashes differ (code excerpts differ) → not an exact match
    assert f_prev["finding_hash"] != f_curr["finding_hash"], "Hashes should differ for case 4"

    delta = _make_delta_from_lists([f_prev], [f_curr])

    assert delta.persisting_count == 1, (
        "Edit-flagged pair must persist as one issue, "
        f"not fixed={delta.fixed_count}/new={delta.new_count}"
    )
    assert delta.persisting[0]["finding_id"] == f_curr["finding_id"]
    assert delta.fixed_count == 0, "Edit-flagged must NOT be marked fixed"
    assert delta.new_count == 0, "Edit-flagged must NOT be marked new"


def test_a_scan_delta_carries_no_adjudication_state():
    """Nothing adjudicates a pair, so a delta must not advertise pairs awaiting one."""
    names = set(ScanDelta.__dataclass_fields__) | set(dir(ScanDelta))
    assert not {n for n in names if "adjudicat" in n}


# ── Case 5: Multiplicity → fix 1 of 2, NOT mis-pair ──────────────────────────


def test_case5_multiplicity_fix_one_of_two():
    """Two findings with same rule/file, fix ONE.
    Delta: 1 fixed, 1 persisting. NOT "1 moved to survivor."
    """
    # Two findings in same file, different code excerpts (different functions)
    f_a = _make_finding(
        code_excerpt="console.log('[auth] sendVerification:', user.email)",
        start_line=53,
        finding_id="finding-A",
    )
    f_b = _make_finding(
        code_excerpt="console.log('[auth] reset password:', user.email)",
        start_line=80,
        finding_id="finding-B",
    )

    # Fix finding A (remove it from curr), keep finding B
    # Note: different line numbers AND different code excerpts → hashes differ
    assert (
        f_a["finding_hash"] != f_b["finding_hash"]
    ), "Two distinct findings must have different hashes"

    delta = _make_delta_from_lists(
        prev_findings=[f_a, f_b],
        curr_findings=[f_b],  # A fixed, B persists
    )

    assert delta.persisting_count == 1, "Finding B should persist (exact hash match)"
    assert delta.fixed_count == 1, "Finding A should be fixed"
    assert delta.new_count == 0

    # Verify the CORRECT finding was marked fixed (A, not B)
    assert delta.fixed[0]["finding_id"] == "finding-A", "Finding A must be fixed, not B"
    assert delta.persisting[0]["finding_id"] == "finding-B", "Finding B must persist, not A"


def test_case5_multiplicity_same_line_different_excerpt():
    """Edge case: two findings with same line but different excerpts.
    After fixing one, the survivor must not absorb the fixed one's identity.
    """
    f_a = _make_finding(
        code_excerpt="console.log(user.ssn)",
        start_line=53,
        finding_id="finding-SSN",
    )
    f_b = _make_finding(
        code_excerpt="console.log(user.email)",
        start_line=53,  # same line!
        finding_id="finding-EMAIL",
    )

    # Fix SSN finding (remove from curr), keep EMAIL
    delta = _make_delta_from_lists(
        prev_findings=[f_a, f_b],
        curr_findings=[f_b],
    )

    assert delta.persisting_count == 1
    assert delta.fixed_count == 1
    # The SSN finding (different code excerpt) is fixed; EMAIL persists
    assert delta.fixed[0]["finding_id"] == "finding-SSN"
    assert delta.persisting[0]["finding_id"] == "finding-EMAIL"


# ── Helper function tests ──────────────────────────────────────────────────────


def test_normalize_snippet_collapses_whitespace():
    assert _normalize_snippet("foo(  bar  )") == "foo( bar )"
    assert _normalize_snippet("  a  b  c  ") == "a b c"


def test_normalize_snippet_empty():
    assert _normalize_snippet("") == ""
    assert _normalize_snippet(None) == ""


def test_line_proximity():
    assert _line_proximity(10, 15, 10) is True
    assert _line_proximity(10, 21, 10) is False
    assert _line_proximity(None, 42, 10) is True  # unknown → conservative


def test_finding_hash_stable_across_whitespace():
    """Same code excerpt with different whitespace → same hash."""
    h1 = compute_finding_hash("sec-013", "src/auth.ts", "console.log(  user.email  )")
    h2 = compute_finding_hash("sec-013", "src/auth.ts", "console.log( user.email )")
    assert h1 == h2, "Hash must be stable across whitespace variations"


def test_finding_hash_differs_on_code_change():
    """Different code excerpts → different hashes (case 4 design requirement)."""
    h1 = compute_finding_hash("sec-013", "src/auth.ts", "console.log(user.email)")
    h2 = compute_finding_hash("sec-013", "src/auth.ts", "console.log('[auth]:', user.email)")
    assert h1 != h2, "Hash must differ when code excerpt changes"


def test_finding_hash_differs_on_file_change():
    h1 = compute_finding_hash("sec-013", "src/auth.ts", "console.log(user.email)")
    h2 = compute_finding_hash("sec-013", "src/other.ts", "console.log(user.email)")
    assert h1 != h2


def test_finding_hash_differs_on_rule_change():
    h1 = compute_finding_hash("sec-013", "src/auth.ts", "console.log(user.email)")
    h2 = compute_finding_hash("sec-008", "src/auth.ts", "console.log(user.email)")
    assert h1 != h2
