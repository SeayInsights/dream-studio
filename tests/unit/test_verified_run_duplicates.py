"""The duplicate registry, the duplicate check and owner approval (work order f4b0cb94).

Each test builds its own git repository and its own registry file in a temporary folder.
"""

from __future__ import annotations

import sqlite3
import os
import subprocess
from dataclasses import replace
from pathlib import Path
from textwrap import dedent

import pytest

from core.verified_runs.approvals import OwnerApproval, OwnerApprovals, _subject_hash
from core.verified_runs.duplicates import (
    MIN_NODES,
    NEAR_THRESHOLD,
    Registry,
    check_duplicates,
    override_subject,
)
from core.verified_runs.isolation import capture, create_run_workspace
from core.verified_runs.providers.base import WorkspacePolicy
from core.verified_runs.pyfunctions import analyze_capture, extract_functions

BASE = dedent("""
    def summarize(rows, key, limit):
        '''Group rows by key and return the largest groups.'''
        groups = {}
        for row in rows:
            value = row.get(key)
            if value is None:
                continue
            bucket = groups.setdefault(value, [])
            bucket.append(row)
        ranked = sorted(groups.items(), key=lambda pair: len(pair[1]), reverse=True)
        result = []
        for name, members in ranked[:limit]:
            total = 0
            for member in members:
                total += member.get("size", 0)
            result.append({"name": name, "count": len(members), "total": total})
        return result
    """)

UNRELATED = dedent("""
    def parse_line(text, separator):
        parts = [p.strip() for p in text.split(separator)]
        if len(parts) < 2:
            raise ValueError("expected a key and a value")
        key, value = parts[0], separator.join(parts[1:])
        if not key:
            raise ValueError("empty key")
        return {key.lower(): value}
    """)

TINY = "def one():\n    return 1\n"


@pytest.fixture(autouse=True)
def _no_machine_git_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return done.stdout.strip()


def _commit(repo: Path, message: str = "c") -> str:
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    target = tmp_path / "target"
    (target / "lib").mkdir(parents=True)
    _git(target, "init", "-q", "-b", "main")
    (target / "lib" / "util.py").write_text(BASE, encoding="utf-8")
    (target / "lib" / "text.py").write_text(UNRELATED + "\n" + TINY, encoding="utf-8")
    (target / "tests").mkdir()
    (target / "tests" / "test_x.py").write_text(
        BASE.replace("summarize", "test_copy"), encoding="utf-8"
    )
    _commit(target, "base")
    return target


@pytest.fixture
def registry(tmp_path: Path, repo: Path) -> Registry:
    reg = Registry(tmp_path / "registry" / "duplicates.db")
    reg.refresh(repo, "HEAD")
    return reg


def info_of(source: str, name: str = "summarize"):
    return extract_functions(source, "new.py")[name]


def test_the_sample_function_is_big_enough_to_be_searched():
    assert info_of(BASE).nodes >= MIN_NODES and info_of(TINY, "one").nodes < MIN_NODES


def test_the_registry_is_its_own_sqlite_file_built_from_a_recorded_commit(tmp_path, repo):
    path = tmp_path / "r" / "duplicates.db"
    reg = Registry(path)
    assert reg.indexed_commit() is None
    report = reg.refresh(repo, "HEAD")
    assert reg.indexed_commit() == report.commit == _git(repo, "rev-parse", "HEAD")
    assert report.functions == 3 and report.files == 2  # tests/ is excluded; util.py + text.py
    with sqlite3.connect(path) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        columns = {r[1] for r in conn.execute("PRAGMA table_info(functions)")}
    assert tables == {"functions", "meta"}
    assert {"path", "qualname", "lineno", "fingerprint", "commit_sha"} <= columns


def test_refreshing_from_a_later_commit_replaces_what_was_there(tmp_path, repo, registry):
    (repo / "lib" / "util.py").unlink()
    later = _commit(repo, "remove util")
    registry.refresh(repo, "HEAD")
    assert registry.indexed_commit() == later
    assert registry.candidates(info_of(BASE)) == []


def test_a_renamed_reformatted_copy_with_a_new_docstring_is_found_as_an_exact_match(registry):
    copy = BASE.replace("summarize", "top_groups").replace("rows", "items").replace("bucket", "b")
    copy = copy.replace(
        "Group rows by key and return the largest groups.", "Totally different words."
    )
    copy = copy.replace("total += member.get", "total+=member.get")
    (hit,) = registry.candidates(info_of(copy, "top_groups"))
    assert (hit.kind, hit.strength, hit.path, hit.qualname) == (
        "exact",
        1.0,
        "lib/util.py",
        "summarize",
    )
    assert hit.lineno == 2 and hit.commit == registry.indexed_commit()
    assert "identical after normalization" in hit.reason


def test_a_copy_with_a_changed_operation_is_not_an_exact_match(registry):
    changed = BASE.replace("total += member.get", "total -= member.get")
    kinds = {c.kind for c in registry.candidates(info_of(changed))}
    assert "exact" not in kinds


def test_a_near_copy_with_a_tweaked_condition_is_found_as_a_similarity_not_a_match(registry):
    near = BASE.replace("if value is None:", 'if value is None or value == "":')
    (hit,) = registry.candidates(info_of(near))
    assert hit.kind == "near" and NEAR_THRESHOLD <= hit.strength < 1.0
    assert "similarity" in hit.reason and "not a match" in hit.reason


def test_a_copy_with_an_added_guard_scores_lower_and_depends_on_the_threshold(registry):
    """Honest about the limit: one added statement in a mid-sized function scores about 0.85, so it is found only at a threshold of 0.85 or lower."""
    guarded = BASE.replace(
        "    groups = {}\n", "    if not rows:\n        return []\n    groups = {}\n"
    )
    assert registry.candidates(info_of(guarded), threshold=0.9) == []
    (hit,) = registry.candidates(info_of(guarded), threshold=0.8)
    assert hit.kind == "near" and 0.8 <= hit.strength < 0.9


def test_a_copy_with_different_constants_has_the_same_structure_and_says_what_differs(registry):
    other = BASE.replace('"size"', '"weight"').replace('"count"', '"n"')
    (hit,) = registry.candidates(info_of(other))
    assert hit.kind == "near" and hit.strength == 1.0
    assert "differs in constants or names" in hit.reason


ELSEWHERE = dedent("""
    def tally(events, window):
        counts = {}
        for event in events:
            stamp = event["time"] // window
            counts[stamp] = counts.get(stamp, 0) + 1
        ordered = sorted(counts)
        average = sum(counts.values()) / len(counts)
        peaks = [s for s in ordered if counts[s] > 2 * average]
        return {"buckets": len(ordered), "peaks": peaks}
    """)


def test_an_unrelated_function_and_a_tiny_one_find_nothing(registry):
    unrelated = info_of(ELSEWHERE, "tally")
    assert unrelated.nodes >= MIN_NODES
    assert registry.candidates(unrelated) == []
    assert registry.candidates(info_of(TINY, "one")) == []


def test_candidates_come_strongest_first(tmp_path, repo):
    (repo / "lib" / "near.py").write_text(
        BASE.replace("summarize", "almost").replace(
            "if value is None:", 'if value is None or value == "":'
        ),
        encoding="utf-8",
    )
    _commit(repo, "add near")
    reg = Registry(tmp_path / "second.db")
    reg.refresh(repo, "HEAD")
    hits = reg.candidates(info_of(BASE, "summarize"), exclude={("lib/util.py", "summarize")})
    assert [h.kind for h in hits] == ["near"]
    hits = reg.candidates(info_of(BASE.replace("summarize", "again"), "again"))
    assert [h.kind for h in hits] == ["exact", "near"]
    assert hits[0].strength > hits[1].strength


def _run(tmp_path: Path, repo: Path, files: dict[str, str], delete: tuple[str, ...] = ()):
    ws = create_run_workspace(repo, tmp_path / "runs", "r1", target_branch="main")
    for name, text in files.items():
        (ws.path / name).parent.mkdir(parents=True, exist_ok=True)
        (ws.path / name).write_text(text, encoding="utf-8")
    for name in delete:
        (ws.path / name).unlink()
    return analyze_capture(ws, capture(ws))


def test_a_new_function_that_copies_an_existing_one_is_flagged_and_the_check_is_not_satisfied(
    tmp_path, repo, registry
):
    changes = _run(tmp_path, repo, {"app/new.py": BASE.replace("summarize", "top_groups")})
    report = check_duplicates(registry, changes, "r1")
    assert report.status == "FLAGGED" and not report.satisfied
    (flag,) = report.flags
    assert (
        flag.key == "app/new.py::top_groups" and flag.candidates[0].key == "lib/util.py::summarize"
    )
    assert "exact duplicate of lib/util.py::summarize" in flag.detail
    assert "reuse it or obtain the owner's approval" in flag.detail


def test_editing_a_function_in_place_does_not_flag_it_against_itself(tmp_path, repo, registry):
    changes = _run(
        tmp_path, repo, {"lib/util.py": BASE.replace("total += member", "total += 2 * member")}
    )
    assert check_duplicates(registry, changes, "r1").status == "CLEAR"


def test_moving_a_function_does_not_flag_it_against_the_copy_that_was_removed(
    tmp_path, repo, registry
):
    changes = _run(tmp_path, repo, {"lib/moved.py": BASE}, delete=("lib/util.py",))
    assert check_duplicates(registry, changes, "r1").status == "CLEAR"


def test_reuse_is_recognised_because_the_flag_is_computed_from_the_final_tree(
    tmp_path, repo, registry
):
    wrapper = "from lib.util import summarize\n\ndef top_groups(rows, key, limit):\n    return summarize(rows, key, limit)\n"
    changes = _run(tmp_path, repo, {"app/new.py": wrapper})
    report = check_duplicates(registry, changes, "r1")
    assert report.status == "CLEAR" and report.satisfied


NEAR = BASE.replace("summarize", "almost").replace(
    "if value is None:", 'if value is None or value == "":'
)
GOOD = (
    "differs from summarize: it returns early on empty input, which callers of this module rely on"
)


def test_a_near_candidate_is_resolved_by_a_reason_per_candidate(tmp_path, repo, registry):
    changes = _run(tmp_path, repo, {"app/new.py": NEAR})
    flagged = check_duplicates(registry, changes, "r1")
    assert (
        flagged.status == "FLAGGED"
        and "no stated reason for: lib/util.py::summarize" in flagged.flags[0].detail
    )
    resolved = check_duplicates(
        registry,
        changes,
        "r1",
        justifications={"app/new.py::almost": {"lib/util.py::summarize": GOOD}},
    )
    assert (
        resolved.status == "RESOLVED"
        and resolved.satisfied
        and resolved.flags[0].status == "justified"
    )


@pytest.mark.parametrize(
    "text", ["", "   ", "TBD", "n/a", "todo", "None", "not applicable", "too short", None, 5]
)
def test_a_placeholder_is_not_a_reason(tmp_path, repo, registry, text):
    changes = _run(tmp_path, repo, {"app/new.py": NEAR})
    report = check_duplicates(
        registry,
        changes,
        "r1",
        justifications={"app/new.py::almost": {"lib/util.py::summarize": text}},
    )
    assert report.status == "FLAGGED"


def test_an_exact_duplicate_cannot_be_justified_away(tmp_path, repo, registry):
    changes = _run(tmp_path, repo, {"app/new.py": BASE.replace("summarize", "top_groups")})
    report = check_duplicates(
        registry,
        changes,
        "r1",
        justifications={"app/new.py::top_groups": {"lib/util.py::summarize": GOOD}},
    )
    assert report.status == "FLAGGED"
    assert any("cannot be justified away" in r for r in report.rejected)


def test_an_unindexed_registry_is_unverified_not_clear(tmp_path, repo):
    changes = _run(tmp_path, repo, {"app/new.py": BASE.replace("summarize", "top_groups")})
    report = check_duplicates(Registry(tmp_path / "empty.db"), changes, "r1")
    assert (
        report.status == "UNVERIFIED"
        and not report.satisfied
        and "nothing was searched" in report.detail
    )


# ---- owner approval ----------------------------------------------------------------------------------------------


def _flagged(tmp_path, repo, registry):
    changes = _run(tmp_path, repo, {"app/new.py": BASE.replace("summarize", "top_groups")})
    flag = check_duplicates(registry, changes, "r1").flags[0]
    return changes, flag


def test_an_override_needs_an_approval_the_owners_side_made_for_exactly_this_function(
    tmp_path, repo, registry
):
    owner = OwnerApprovals(tmp_path / "studio-home")
    changes, flag = _flagged(tmp_path, repo, registry)
    approval = owner.approve(override_subject("r1", flag.function))
    report = check_duplicates(
        registry, changes, "r1", overrides={flag.key: approval}, approvals=owner
    )
    assert (
        report.status == "RESOLVED"
        and report.overrides == [flag.key]
        and report.flags[0].status == "overridden"
    )


def test_an_override_is_refused_when_it_was_not_made_by_the_owner_for_this_subject(
    tmp_path, repo, registry
):
    owner = OwnerApprovals(tmp_path / "studio-home")
    changes, flag = _flagged(tmp_path, repo, registry)
    good = owner.approve(override_subject("r1", flag.function))
    other_run = owner.approve(override_subject("r2", flag.function))
    other_fn = owner.approve(
        {**override_subject("r1", flag.function), "function": "app/new.py::other"}
    )
    other_code = owner.approve(override_subject("r1", replace(flag.function, fingerprint="0" * 64)))
    forged = OwnerApproval(good.subject_hash, good.issued_at, "f" * 64)
    backdated = OwnerApproval(good.subject_hash, "2020-01-01T00:00:00+00:00", good.mac)
    stranger = OwnerApprovals(tmp_path / "another-home").approve(
        override_subject("r1", flag.function)
    )
    for bad in (
        other_run,
        other_fn,
        other_code,
        forged,
        backdated,
        stranger,
        None,
        "approved",
        {"mac": "x"},
    ):
        report = check_duplicates(
            registry, changes, "r1", overrides={flag.key: bad}, approvals=owner
        )
        assert report.status == "FLAGGED", bad
        assert report.overrides == []
    # With no approvals checker at all, an override is just a claim.
    assert check_duplicates(registry, changes, "r1", overrides={flag.key: good}).status == "FLAGGED"


def test_owner_approval_with_no_key_yet_refuses_and_does_not_create_one(tmp_path):
    owner = OwnerApprovals(tmp_path / "home")
    subject = {"x": 1}
    approval = OwnerApproval(_subject_hash(subject), "2020-01-01T00:00:00+00:00", "c" * 64)
    assert (
        owner.verify(approval, subject) is False
    )  # a subject that matches, so only the missing key can refuse it
    assert not owner.key_path.exists()


def test_the_provider_cannot_read_the_approval_key_through_the_mediated_tools(tmp_path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    owner = OwnerApprovals(tmp_path / "studio-home")
    owner.approve({"x": 1})
    policy = WorkspacePolicy(ws)
    assert not policy.decide("Read", {"file_path": str(owner.key_path)}).allow
    assert not policy.decide("Write", {"file_path": str(owner.key_path)}).allow
    assert not policy.decide("Bash", {"command": f"type {owner.key_path}"}).allow


def test_the_threshold_page_states_the_constants_the_code_uses():
    """The numbers were measured before they were fixed; if one changes, the page has to be re-measured and rewritten."""
    page = (
        Path(__file__).resolve().parents[2]
        / "docs"
        / "verified-runs"
        / "duplicate-threshold-measurement.md"
    ).read_text(encoding="utf-8")
    assert f"- Minimum size: {MIN_NODES} syntax nodes" in page
    assert f"- Near threshold: {NEAR_THRESHOLD:.2f}" in page
    assert "does not establish" in page and "one person judged" in page
