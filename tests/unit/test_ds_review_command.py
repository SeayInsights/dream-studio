"""`ds review` — the door, and the one substitution it must refuse.

The round table has carried `--repo-root`, `--seat`, `--lane`, `--all` and `--json` for a
while, reachable only as `py -m core.gates.round_table`. A capability the CLI does not
expose is one every caller has to name an internal module for. These pin that the door
exists and that `--pr` means what it says.
"""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from interfaces.cli.commands import review as review_cmd


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    """Seat-provider pins live in config.json -- isolate it the same way
    tests/integration/test_state.py does for every other config.json test."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("DREAM_STUDIO_HOME", raising=False)
    return tmp_path


def _args(**overrides) -> argparse.Namespace:
    base = {
        "repo": None,
        "pr": None,
        "seat": None,
        "lane_id": None,
        "all_seats": False,
        "no_detectors": True,
        "json": True,
        "provider": None,
        "model": None,
        "effort": None,
        "force_new_round": False,
        "coverage": False,
        # The real parser always defines these two and the command reads them directly,
        # so a Namespace that omits them is not one the parser could have produced.
        "dispatch": False,
        "work_order": None,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


# ── the door exists ─────────────────────────────────────────────────────────


def test_ds_exposes_review():
    """The whole point of D17: reachable as `ds review`, not only as a module path."""
    from interfaces.cli import ds

    parser = ds.build_parser() if hasattr(ds, "build_parser") else None
    if parser is None:
        # Fall back to the source: the three wiring points must all be present, because
        # an import without a register() is a command that exists and cannot be reached.
        import pathlib

        source = pathlib.Path(ds.__file__).read_text(encoding="utf-8")
        assert "import review as review_cmd" in source
        assert "review_cmd.register(subcommands)" in source
        assert 'args.command == "review"' in source
        return
    action = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    assert "review" in action.choices


def test_the_review_parser_carries_repo_and_pr():
    """D17 names both flags; a door missing one is the module path with extra steps."""
    sub = argparse.ArgumentParser().add_subparsers()
    review_cmd.register(sub)
    flags = {
        option for action in sub.choices["review"]._actions for option in action.option_strings
    }
    assert {"--repo", "--pr", "--seat", "--lane", "--all", "--json"} <= flags


# ── --pr must not degrade into a review of something else ───────────────────


def _completed(returncode: int, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def test_pr_paths_are_the_prs_files():
    with mock.patch.object(
        review_cmd.subprocess, "run", return_value=_completed(0, "a/b.py\nc/d.md\n")
    ):
        assert review_cmd.pr_changed_paths("812") == ["a/b.py", "c/d.md"]


def test_a_pr_that_cannot_be_read_raises_rather_than_returning_empty():
    """An empty list is how `changed_paths` says "I could not tell", and its caller reads
    that as a reason to convene EVERYTHING. Correct there; a misreport here."""
    with mock.patch.object(
        review_cmd.subprocess, "run", return_value=_completed(1, stderr="no pull requests found")
    ):
        with pytest.raises(RuntimeError, match="no pull requests found"):
            review_cmd.pr_changed_paths("99999")


def test_missing_gh_is_named_not_swallowed():
    with mock.patch.object(review_cmd.subprocess, "run", side_effect=FileNotFoundError()):
        with pytest.raises(RuntimeError, match="not on PATH"):
            review_cmd.pr_changed_paths("812")


def test_a_pr_with_no_files_refuses():
    """Zero files would become `paths=[]`, which convene() reads as "review everything"."""
    with mock.patch.object(review_cmd.subprocess, "run", return_value=_completed(0, "\n")):
        with pytest.raises(RuntimeError, match="no changed files"):
            review_cmd.pr_changed_paths("812")


def test_dispatch_refuses_instead_of_convening_when_the_pr_cannot_be_read(capsys):
    """THE MUTANT THIS EXISTS FOR. A `--pr` that fell back to the local change set would
    print a full, plausible report that the operator reads as being about the PR. The
    failure has to reach the exit code, and convene must never be called."""
    with mock.patch.object(review_cmd, "pr_changed_paths", side_effect=RuntimeError("boom")):
        with mock.patch("core.gates.round_table.convene") as convened:
            rc = review_cmd.dispatch(_args(pr="812"), source_root=None, dream_studio_home=None)
    assert rc == 2
    assert not convened.called, "convened anyway -- the report would misname its subject"
    assert "boom" in capsys.readouterr().err


def test_dispatch_hands_the_prs_paths_to_convene():
    """The wiring, not the pieces: nothing above proves dispatch passes `paths` through."""
    with mock.patch.object(review_cmd, "pr_changed_paths", return_value=["x/y.py"]):
        with mock.patch(
            "core.gates.round_table.convene", return_value={"status": "pass", "lanes": []}
        ) as convened:
            rc = review_cmd.dispatch(_args(pr="812"), source_root=None, dream_studio_home=None)
    assert rc == 0
    assert convened.call_args.kwargs["paths"] == ["x/y.py"]


def test_without_pr_convene_chooses_its_own_change_set():
    """`paths=None` is what lets convene fall back to git -- passing [] would mean
    "review everything" and passing the local diff would duplicate its logic."""
    with mock.patch(
        "core.gates.round_table.convene", return_value={"status": "pass", "lanes": []}
    ) as convened:
        review_cmd.dispatch(_args(), source_root=None, dream_studio_home=None)
    assert convened.call_args.kwargs["paths"] is None


def test_an_unknown_seat_exits_two_rather_than_reporting_clean():
    with mock.patch("core.gates.round_table.convene", side_effect=KeyError("no such seat")):
        rc = review_cmd.dispatch(
            _args(seat="Nonexistent"), source_root=None, dream_studio_home=None
        )
    assert rc == 2


def test_a_failing_report_exits_one():
    with mock.patch("core.gates.round_table.convene", return_value={"status": "fail", "lanes": []}):
        rc = review_cmd.dispatch(_args(), source_root=None, dream_studio_home=None)
    assert rc == 1


# ── seat-provider pins: convene nothing, store a config.json preference ─────


def test_set_seat_provider_stores_a_pin(isolated_home, capsys):
    with mock.patch("core.gates.round_table.convene") as convened:
        rc = review_cmd.dispatch(
            _args(set_seat_provider="security-review", provider="codex", model="opus"),
            source_root=None,
            dream_studio_home=None,
        )
    assert rc == 0
    assert not convened.called, "a standing config preference convened the bench"
    from core.config import seat_providers

    assert seat_providers.get_seat_provider("security-review") == {
        "provider": "codex",
        "model": "opus",
    }


def test_set_seat_provider_without_provider_is_refused(capsys):
    rc = review_cmd.dispatch(
        _args(set_seat_provider="security-review"), source_root=None, dream_studio_home=None
    )
    assert rc == 2
    assert "--set-seat-provider needs --provider" in capsys.readouterr().err


def test_provider_flag_without_set_seat_provider_is_refused(capsys):
    rc = review_cmd.dispatch(_args(provider="codex"), source_root=None, dream_studio_home=None)
    assert rc == 2
    assert "--provider only means something with --set-seat-provider" in capsys.readouterr().err


def test_set_seat_provider_unknown_provider_is_reported_not_raised(isolated_home, capsys):
    rc = review_cmd.dispatch(
        _args(set_seat_provider="security-review", provider="not-a-real-tool"),
        source_root=None,
        dream_studio_home=None,
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert '"ok": false' in out.lower()
    from core.config import seat_providers

    assert seat_providers.get_seat_provider("security-review") is None


def test_clear_seat_provider_removes_a_pin(isolated_home):
    from core.config import seat_providers

    seat_providers.set_seat_provider("security-review", provider="codex")
    rc = review_cmd.dispatch(
        _args(clear_seat_provider="security-review"), source_root=None, dream_studio_home=None
    )
    assert rc == 0
    assert seat_providers.get_seat_provider("security-review") is None


def test_list_seat_providers_reports_every_pin(isolated_home, capsys):
    from core.config import seat_providers

    seat_providers.set_seat_provider("security-review", provider="codex")
    rc = review_cmd.dispatch(
        _args(list_seat_providers=True), source_root=None, dream_studio_home=None
    )
    assert rc == 0
    assert "security-review" in capsys.readouterr().out


# ── --force-new-round ────────────────────────────────────────────────────────


def test_the_review_parser_carries_force_new_round():
    sub = argparse.ArgumentParser().add_subparsers()
    review_cmd.register(sub)
    flags = {
        action.option_strings[0]
        for action in sub.choices["review"]._actions
        if action.option_strings
    }
    assert "--force-new-round" in flags


def test_force_new_round_without_dispatch_is_refused(capsys):
    rc = review_cmd.dispatch(_args(force_new_round=True), source_root=None, dream_studio_home=None)
    assert rc == 2
    assert "--force-new-round only means something with --dispatch" in capsys.readouterr().err


# ── --coverage: the 15-dimension visibility report ──────────────────────────


def test_the_review_parser_carries_coverage():
    sub = argparse.ArgumentParser().add_subparsers()
    review_cmd.register(sub)
    flags = {
        option for action in sub.choices["review"]._actions for option in action.option_strings
    }
    assert "--coverage" in flags


def test_coverage_convenes_nothing():
    """A standing report over the registry, not a question about any one change set --
    same shape as the seat-provider doors above."""
    with mock.patch("core.gates.round_table.convene") as convened:
        rc = review_cmd.dispatch(_args(coverage=True), source_root=None, dream_studio_home=None)
    assert rc == 0
    assert not convened.called, "a standing coverage report convened the bench"


def test_coverage_prints_every_dimension_by_name(capsys):
    """End-to-end through the real command dispatch and the real coverage module --
    nothing here is mocked, so this proves the CLI door actually prints the report, not
    just that the underlying function returns the right data."""
    rc = review_cmd.dispatch(
        _args(coverage=True, json=False), source_root=None, dream_studio_home=None
    )
    out = capsys.readouterr().out
    assert rc == 0
    for gap_name in ("Performance", "API versioning", "Licensing", "Accessibility", "Mobile"):
        assert gap_name in out
    assert "0 lane(s)" in out
    # Accessibility is NOT a flat zero -- a real lane already covers it, filed under a
    # different seat. The CLI must print that fact, not a false "0 lane(s)" beside it.
    assert "1 lane(s)" in out
    for seat_name in (
        "Access and reach",
        "Boundary semantics",
        "Chair and verdict owner",
        "Claim integrity",
        "Finding integrity",
        "Gate and test integrity",
        "Interface conformance",
        "Irreversible operations",
        "Publication and provenance",
        "The receiver's view",
    ):
        assert seat_name in out


def test_coverage_json_reports_the_same_fifteen_dimensions(capsys):
    rc = review_cmd.dispatch(
        _args(coverage=True, json=True), source_root=None, dream_studio_home=None
    )
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert len(doc["dimensions"]) == 15
    assert doc["drift"] == []
    by_dimension = {row["dimension"]: row for row in doc["dimensions"]}

    genuine_gaps = {"Performance", "API versioning", "Licensing", "Mobile"}
    for name in genuine_gaps:
        assert by_dimension[name]["covered"] is False
        assert by_dimension[name]["lane_count"] == 0

    # Accessibility has no DEDICATED seat (still true) but IS covered, via the real
    # `accessibility` lane filed under "Interface conformance" -- the fix this test locks
    # in. Reporting it inside `genuine_gaps` above would be the exact bug that shipped
    # and got caught in review.
    accessibility = by_dimension["Accessibility"]
    assert accessibility["covered"] is True
    assert accessibility["dedicated_seat"] is False
    assert accessibility["match_kind"] == "lane_override"
    assert accessibility["lane_count"] == 1
    assert accessibility["lane_ids"] == ["accessibility"]


def test_coverage_with_repo_is_refused(capsys):
    """--coverage always reads Dream Studio's own registry; --repo would silently be
    ignored rather than honoured, which `_companion_flags` refuses instead."""
    rc = review_cmd.dispatch(
        _args(coverage=True, repo="/some/other/project"), source_root=None, dream_studio_home=None
    )
    assert rc == 2
    assert "--coverage" in capsys.readouterr().err
