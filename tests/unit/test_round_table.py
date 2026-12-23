"""The round table convenes, and says plainly when it has answered nothing.

Operator instruction, 2026-09-09: "use the round table to review anything before it is
pushed." `canonical/review_lanes.yml` holds the questions and `review_lane_registry` proves
each is answerable — but proving a lane is answerable is not asking it, and the lanes
decided by judgment had nothing surfacing them when a reviewer needed them. No count is
stated: the registry is the count, and a second copy of it here can only drift — which
it already had, reading "three of the six" against eight lanes.

THE FIRST CONVENING FOUND A DEFECT IN THE CONVENER. `status` was "pass" whenever no detector
came back unclean — and under `run_detectors=False` no detector is anything, so a caller
reading `status` alone saw a pass from a run that checked nothing. That is the Warden's own
lane (two sites deciding one question, one on a subset of the evidence) landing on the module
that convenes the Warden. It is pinned first below, because a fail-open in a review surface
is worse than the defects the surface exists to find.
"""

from __future__ import annotations

from fnmatch import fnmatch, fnmatchcase
from pathlib import Path

import pytest
import yaml

from core.gates import round_table
from core.gates.round_table import convene

REPO_ROOT = Path(__file__).resolve().parents[2]


def _lane_ids() -> set[str]:
    data = yaml.safe_load(
        (REPO_ROOT / "canonical" / "review_lanes.yml").read_text(encoding="utf-8")
    )
    return {lane["id"] for lane in data["lanes"]}


def test_recorded_review_refuses_a_failed_committed_diff(monkeypatch, tmp_path):
    import subprocess

    monkeypatch.setattr(
        round_table.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 128, "", "bad revision"),
    )
    with pytest.raises(RuntimeError, match="cannot determine committed review paths"):
        round_table.changed_paths(tmp_path, commit="a" * 40, base="b" * 40)


# ── the fail-open the first convening found ─────────────────────────────────


def test_a_listing_that_ran_nothing_is_not_a_pass():
    """THE WARDEN'S LANE, APPLIED TO THE CONVENER, and it found something.

    `--no-detectors` is a listing; the help text says it "answers nothing". Reporting
    `status: pass` for it made "nobody looked" indistinguishable from "nobody found
    anything" — the exact substitution every lane at this table exists to refuse.
    """
    report = convene(run_detectors=False)

    assert report["status"] == "unchecked", report["status"]
    assert report["detectors_run"] == 0
    assert report["detectors_unclean"] == []


def test_the_rendered_listing_says_it_answered_nothing():
    """A human reads the render, not the dict. If the dict is honest and the text is not,
    the text is what misleads."""
    rendered = round_table._render(convene(run_detectors=False))
    assert "UNCHECKED" in rendered
    assert "answers nothing" in rendered


def test_an_unchecked_listing_does_not_fail_the_command():
    """`--no-detectors` is a deliberate listing, so it exits 0 — but the report it prints
    says `unchecked`, which is the distinction that matters."""
    assert round_table.main(["--no-detectors"]) == 0


# ── every seated lane reaches the table ─────────────────────────────────────


def test_every_registered_lane_takes_a_seat():
    """A lane the table does not convene is a lane nobody asks.

    The registry is the source of truth; this asserts the convener reads all of it rather
    than a subset it happened to know about when it was written.
    """
    # all_seats, because lanes now fire on relevance to the change set; the claim here
    # is that the convener reads the WHOLE registry, not that every lane is relevant.
    report = convene(run_detectors=False, all_seats=True)
    seated = {seat["lane"] for seat in report["lanes"]}
    assert seated == _lane_ids(), _lane_ids() ^ seated


def test_a_graded_lane_arrives_with_its_question_and_fixture():
    """The whole point of surfacing a judgment lane: the reviewer gets the question and the
    fixture that teaches the shape, not just a lane id."""
    report = convene(run_detectors=False)
    graded = [seat for seat in report["lanes"] if seat["kind"] == "graded"]

    assert graded, "no graded lane was seated"
    for seat in graded:
        assert seat["question"].endswith("?"), seat
        assert seat["fixture"].startswith("tests/evals/"), seat
        assert (REPO_ROOT / seat["fixture"]).is_file(), seat["fixture"]


def test_a_declared_judgment_lane_arrives_with_what_is_missing():
    report = convene(run_detectors=False)
    declared = [seat for seat in report["lanes"] if seat["kind"] == "judgment"]

    assert declared, "no declared-judgment lane was seated"
    for seat in declared:
        assert len(seat["why"]) >= 40, seat


def test_a_detector_that_cannot_be_run_is_reported_unclean():
    """Fail closed. Silence from a check that never ran is indistinguishable from a clean
    result, which is the shape `core/gates/fail_open_probe.py` exists for."""
    clean, detail = round_table._run_detector("py -m core.gates.no_such_detector_module")
    assert clean is False
    assert detail

    clean, detail = round_table._run_detector("this-is-not-an-executable-at-all")
    assert clean is False
    assert "could not run" in detail


def test_the_table_stops_at_its_own_budget(monkeypatch):
    """THE MACHINIST'S LANE, APPLIED TO THE CONVENER. Each detector is bounded at 600s and
    nothing bounded the total; the registry is authored rather than data-driven, so the
    count is small today -- and "small today" is what that lane refuses.

    A lane skipped for budget is reported UNCLEAN, not clean, for the same reason a detector
    that cannot run is.
    """
    monkeypatch.setattr(round_table, "_TABLE_BUDGET_S", -1.0)
    monkeypatch.setattr(
        round_table,
        "_run_detector",
        lambda command, repo_root=None: pytest.fail("budget was not honoured"),
    )

    # ALL SEATS, NOT THE SCOPE-NARROWED SET. Scope selection is relative to whatever this
    # process's own change set happens to be at test time -- a real diff that touches no
    # docs/*.md file scopes out the registry's one detector lane (Docs, style, and
    # attribution), and this test's premise (a detector lane exists to skip for budget)
    # would then be false for a reason that has nothing to do with the budget.
    report = convene(run_detectors=True, all_seats=True)

    assert report["status"] == "fail"
    # DERIVED, NOT TRANSCRIBED. This read `== 3`, which is the number of detector lanes
    # the registry happened to hold -- correct today and a false failure the moment a
    # fourth is added. The property is that EVERY detector lane was skipped for budget
    # and every one reported unclean, which is what the assertion actually means.
    detector_lanes = [s["lane"] for s in report["lanes"] if s["kind"] == "detector"]
    assert detector_lanes, "no detector lane was seated"
    assert sorted(report["detectors_unclean"]) == sorted(detector_lanes), report
    for seat in report["lanes"]:
        if seat["kind"] == "detector":
            assert "budget" in seat["detail"], seat


def test_the_seat_column_fits_the_longest_seat():
    """THE INTERPRETER'S SECOND LANE, ASKED OF THIS MODULE AND IT FOUND SOMETHING.

    `_SEAT_WIDTH` was a hardcoded 14 under a comment reading "wide enough for the longest
    seat, so the table reads as a table" -- the promise in prose, kept by nothing. Seating
    "The Interpreter" (15 characters) overflowed it and shifted every question one space
    left. Nothing raised: a misaligned table still looks like a table, which is exactly that
    lane's signature -- a producer grows a vocabulary member and the far end renders it
    wrong instead of refusing it.

    So the width is derived, and this pins the derivation rather than the number. It fails
    for a seat added later without touching the constant, which the constant could not do.
    """
    report = convene(run_detectors=False)
    width = round_table._seat_width(report)

    longest = max(len(seat["seat"]) for seat in report["lanes"])
    assert width >= longest, f"the column truncates {longest}-character seats"

    # And every rendered seat cell really is padded to that width -- deriving the number is
    # no use if the format string still reads the old constant, which is how the constant
    # would have stayed decorative.
    rendered = round_table._render(report)
    for seat in report["lanes"]:
        if seat["kind"] == "detector":
            continue
        # AN ABSTAINING SEAT RENDERS ITS REASON, NOT ITS QUESTION -- it is seated with
        # nothing to judge yet, so no question is put to the reader. Still checked for
        # padding here rather than skipped: excluding it from the alignment test is how a
        # column would quietly stop fitting the longest seat, which is the one that
        # abstains.
        cell = seat.get("abstained_why") if seat.get("abstained") else seat["question"]
        assert f"  {seat['seat']:<{width}} {cell}" in rendered, seat["seat"]


def test_a_seat_longer_than_the_floor_still_aligns(monkeypatch):
    """Drives the failure directly, since every seat today happens to fit the derived
    width -- a test that only reads the current registry would pass on the hardcoded
    constant it replaced."""
    report = convene(run_detectors=False, all_seats=True)
    report["lanes"] = list(report["lanes"]) + [
        {
            "seat": "An Extremely Long Seat Name That Outgrows Every Real One",
            "lane": "a-hypothetical-lane",
            "question": "does the column still line up?",
            "signature": "s",
            "kind": "judgment",
            "why": "x" * 40,
        }
    ]

    width = round_table._seat_width(report)
    assert width == len("An Extremely Long Seat Name That Outgrows Every Real One")

    rendered = round_table._render(report)
    question_columns = {
        line.index("does the column still line up?")
        for line in rendered.splitlines()
        if "does the column still line up?" in line
    }
    # Derived, not named: hardcoding a seat here is how this test rotted the last time
    # the roster changed. Any real judgment seat proves the column moved with it.
    real_seat = next(
        s["seat"]
        for s in report["lanes"]
        if s["kind"] != "detector" and s["lane"] != "a-hypothetical-lane"
    )
    warden = [line for line in rendered.splitlines() if line.strip().startswith(real_seat)]
    assert warden, f"{real_seat}'s row should be rendered"
    assert question_columns, "the long seat's question should be rendered"
    # The long seat pushed the column out; the Warden's question must move with it.
    assert len(warden[0]) - len(warden[0].lstrip()) == 2
    assert warden[0].index("Two sites") == min(question_columns)


# ── WO 09118a8e: another project convenes its own table ─────────────────────


def _foreign_project(tmp_path, lanes_yaml: str):
    """A second tree with a registry of its own."""
    registry = tmp_path / "canonical" / "review_lanes.yml"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(lanes_yaml, encoding="utf-8")
    return tmp_path


FOREIGN_LANE = """
lanes:
  - id: a-lane-that-exists-only-over-there
    seat: The Warden
    question: >
      Does the other project's own question get asked when its own table convenes?
    signature: >
      A convener that reads its own registry regardless of the tree it was pointed at would
      ask this repository's questions about somebody else's code.
    precedent: >
      WO 09118a8e. The convener resolved the registry from its own tree, so another project
      could only ever be asked dream-studio's questions.
    judgment: true
    why: >
      A fixture lane, present to prove the registry travelled with the tree rather than with
      the convener. It answers nothing about the code under review.
    measurement: >
      Not measured; this lane exists only inside a test fixture and is never registered in
      the shipped registry.
"""


def test_the_table_convenes_against_another_repo(tmp_path):
    """THE POINT OF THE WORK ORDER. The other project's lane is asked, and this repo's are
    not -- which is only provable because the fixture registry differs from the shipped one.
    """
    foreign = _foreign_project(tmp_path, FOREIGN_LANE)

    report = convene(run_detectors=False, repo_root=foreign)
    seated = {seat["lane"] for seat in report["lanes"]}

    assert seated == {"a-lane-that-exists-only-over-there"}, seated
    # And none of this repository's lanes leaked in.
    assert not (seated & _lane_ids()), seated & _lane_ids()


def test_a_project_with_no_registry_raises_rather_than_reporting_a_clean_table(tmp_path):
    """A convening that asked nothing is not a clean review. Reporting an empty table would
    make "this project has no lanes" indistinguishable from "this project passed"."""
    import pytest

    with pytest.raises(FileNotFoundError, match="no review-lane registry"):
        convene(run_detectors=False, repo_root=tmp_path)


# ── project-local lanes (core.work_orders.project_review_lanes) ────────────


PROJECT_LANE_YAML = """
mode: add
lanes:
  - id: a-project-specific-lane
    seat: PCI Scope
    question: >
      Does this change touch anything in the cardholder data environment?
    signature: >
      A file under payments/ or checkout/ changed with no PCI reviewer sign-off noted
      in the PR body.
    precedent: >
      Filed after an internal audit found three merged PRs touching payment capture
      with no compliance review recorded anywhere.
    measurement: >
      No automatable predicate exists for "touches CDE" without a maintained
      file-ownership map, so this is judgment rather than a detector.
    model: sonnet
    judgment: true
    why: >
      No maintained CDE file-ownership map exists yet to turn this into a detector.
"""


def test_a_marker_only_project_gets_ds_bench_plus_its_own_lane(tmp_path):
    """The point of this feature: a tree with NO full registry of its own, only the
    marker, gets Dream Studio's own bench as the base, extended by its own lane -- not
    replaced by it, and not refused for lack of a full registry of its own."""
    (tmp_path / ".ds-review-lanes.yml").write_text(PROJECT_LANE_YAML, encoding="utf-8")

    report = convene(run_detectors=False, repo_root=tmp_path)
    seated = {seat["lane"] for seat in report["lanes"]}

    assert "a-project-specific-lane" in seated
    # Dream Studio's own bench is still there underneath it -- this is ADD, not REPLACE.
    assert _lane_ids() <= seated


def test_marker_mode_replace_on_a_marker_only_project_uses_only_its_own_lanes(tmp_path):
    (tmp_path / ".ds-review-lanes.yml").write_text(
        PROJECT_LANE_YAML.replace("mode: add", "mode: replace"), encoding="utf-8"
    )

    report = convene(run_detectors=False, repo_root=tmp_path)
    seated = {seat["lane"] for seat in report["lanes"]}

    assert seated == {"a-project-specific-lane"}


def test_marker_layers_onto_a_projects_own_full_registry(tmp_path):
    """A tree with BOTH its own full registry (see test_the_table_convenes_against_
    another_repo above) AND a marker gets both, additively -- the marker is not limited
    to the marker-only case."""
    foreign = _foreign_project(tmp_path, FOREIGN_LANE)
    (foreign / ".ds-review-lanes.yml").write_text(PROJECT_LANE_YAML, encoding="utf-8")

    report = convene(run_detectors=False, repo_root=foreign)
    seated = {seat["lane"] for seat in report["lanes"]}

    assert seated == {"a-lane-that-exists-only-over-there", "a-project-specific-lane"}


def test_a_malformed_marker_raises_naming_the_problem_rather_than_falling_back_silently(
    tmp_path,
):
    """A present-but-broken marker must not silently fall back to Dream Studio's own
    bench as if nothing were written -- see project_review_lanes.load_and_validate's own
    docstring for why that would be the wrong direction to fail in."""
    (tmp_path / ".ds-review-lanes.yml").write_text("mode: not-a-real-mode\n", encoding="utf-8")

    with pytest.raises(ValueError, match="not-a-real-mode"):
        convene(run_detectors=False, repo_root=tmp_path)


def test_a_marker_with_no_registry_anywhere_still_raises(tmp_path, monkeypatch):
    """Guards the guard: even with a marker present, if Dream Studio's own bench cannot
    be found either (both this call's own root AND the convener's own source tree lack a
    registry), this must raise -- not silently convene only the project's own lane as if
    that were the whole story."""
    (tmp_path / ".ds-review-lanes.yml").write_text(PROJECT_LANE_YAML, encoding="utf-8")
    monkeypatch.setattr(round_table, "REPO_ROOT", tmp_path / "nonexistent-ds-root")

    with pytest.raises(FileNotFoundError, match="no review-lane registry"):
        convene(run_detectors=False, repo_root=tmp_path)


def test_a_detector_that_cannot_be_retargeted_is_unclean_not_clean(tmp_path, monkeypatch):
    """THE FAIL-CLOSED PROPERTY, and the reason the whole feature is safe.

    A detector without `--repo-root` exits 2 with "unrecognized arguments". The tempting
    reading -- drop the flag and run anyway -- would scan the convener's own install and
    report that as the other project's result: compared-nothing-reported-clean with an extra
    step. So it is reported as a lane that could not be pointed at the target.
    """
    calls: list[list[str]] = []

    class _Rejected:
        returncode = 2
        stdout = ""
        stderr = "error: unrecognized arguments: --repo-root /somewhere"

    def _fake_run(argv, **kwargs):
        calls.append(argv)
        return _Rejected()

    monkeypatch.setattr(round_table.subprocess, "run", _fake_run)

    clean, detail = round_table._run_detector("py -m core.gates.untested_fallback", tmp_path)
    assert clean is False
    assert "could not be pointed at the target" in detail, detail
    assert "--repo-root" in calls[0], calls[0]


def test_a_same_repo_convening_does_not_pass_the_flag(monkeypatch):
    """Nothing about the existing behaviour changes: the flag is appended only when the
    target differs from the convener's own root, so a lane whose detector predates this work
    still runs here exactly as before."""
    calls: list[list[str]] = []

    class _Ok:
        returncode = 0
        stdout = "fine"
        stderr = ""

    monkeypatch.setattr(
        round_table.subprocess, "run", lambda argv, **k: (calls.append(argv), _Ok())[1]
    )

    round_table._run_detector("py -m core.gates.untested_fallback", round_table.REPO_ROOT)
    assert "--repo-root" not in calls[0], calls[0]


# ── each seat callable on its own ───────────────────────────────────────────


def test_a_single_seat_can_be_convened_and_a_typo_fails():
    """One reviewer type at a time -- and an unknown seat RAISES with the valid set named.

    Silently convening nothing for a typo would report a clean review of everything, which
    is the substitution every lane at this table exists to refuse.
    """
    import pytest

    # "Test-integrity inquisitor" was merged into "Gate and test integrity" in D13. The
    # lane is untouched -- only the seat holding it changed -- so this convenes the seat
    # that now answers it.
    one = convene(run_detectors=False, seat="Gate and test integrity")
    seats = {seat["seat"] for seat in one["lanes"]}
    assert seats == {"Gate and test integrity"}, seats
    assert len(one["lanes"]) < len(convene(run_detectors=False, all_seats=True)["lanes"])

    # The refusal must NAME the valid set, so a typo is one keystroke from fixed rather
    # than a guess. Matching on a seat that is actually on the roster, since the point is
    # that the message lists them -- an assertion against a merged-away name would pass
    # only while that name lingered in the error text.
    with pytest.raises(KeyError, match="Gate and test integrity"):
        convene(run_detectors=False, seat="Gate and test integriti")

    lane = convene(run_detectors=False, lane_id="a-test-that-cannot-fail")
    assert [seat["lane"] for seat in lane["lanes"]] == ["a-test-that-cannot-fail"]

    with pytest.raises(KeyError, match="a-test-that-cannot-fail"):
        convene(run_detectors=False, lane_id="no-such-lane")


def test_every_detector_lane_can_be_pointed_at_another_project():
    """THE GAP THE FAIL-CLOSED PATH FOUND, pinned so it cannot come back.

    Portability was delivered claiming 4 files were the critical path, because
    `event_backed_write.offenders()` already took a `repo_root`. It did -- and its CLI did
    not, so the convener could not point that lane anywhere. It reported "could not be
    pointed at the target tree" rather than scanning its own install and calling another
    project's review clean, which is the safety property working, and it surfaced a wrong
    count instead of hiding it.

    Asserted by DRIVING each detector with the flag rather than by reading its source: a
    grep for "--repo-root" would pass on a module that accepts the flag and ignores it.
    """
    import subprocess
    import sys

    lanes = [
        lane
        for lane in yaml.safe_load(
            (REPO_ROOT / "canonical" / "review_lanes.yml").read_text(encoding="utf-8")
        )["lanes"]
        if "detector" in lane
    ]
    assert lanes, "no detector lane is registered"

    unpointable = []
    for lane in lanes:
        argv = lane["detector"].split()
        if argv and argv[0] in ("py", "python", "python3"):
            argv[0] = sys.executable
        proc = subprocess.run(
            argv + ["--repo-root", str(REPO_ROOT), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
        )
        if "--repo-root" not in (proc.stdout or "") + (proc.stderr or ""):
            unpointable.append(lane["id"])

    assert not unpointable, (
        f"these lanes cannot be pointed at another project: {unpointable}."
        " The convener reports them as unclean rather than scanning its own tree, so a"
        " lane added without the flag makes every foreign convening report a finding."
    )


# ── WO 09118a8e task 3: the table ships, and says what it could not check ───


def _fake_install(tmp_path):
    """A plugin-shaped install: `review/` only, no `core.gates` anywhere."""
    import shutil
    import subprocess

    review = tmp_path / "review"
    review.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(REPO_ROOT / "canonical" / "review_lanes.yml", review / "review_lanes.yml")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, timeout=120)
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True, timeout=120)
    return tmp_path


def test_an_install_without_the_repo_can_still_convene(tmp_path):
    """THE POINT OF THE TASK. `dist/plugin` shipped agents and skills only, so an install
    got the lanes as PROSE in a projected SKILL.md -- guidance where a rule belongs, for
    that project.

    The registry now travels in `review/review_lanes.yml`, and `registry_for` finds either
    layout. Asserted by resolving against a tree that has ONLY the shipped layout, so a
    convener still reading `canonical/` would fail here.
    """
    install = _fake_install(tmp_path)

    resolved = round_table.registry_for(install)
    assert resolved.name == "review_lanes.yml"
    assert resolved.parent.name == "review", resolved
    assert resolved.is_file()

    report = convene(run_detectors=False, repo_root=install, all_seats=True)
    assert {seat["lane"] for seat in report["lanes"]} == _lane_ids()


def test_the_source_layout_wins_when_both_exist(tmp_path):
    """A developer in the repo must be asked the repo's LIVE questions, not a stale copy
    inside `dist/`. Both layouts present, canonical chosen."""
    install = _fake_install(tmp_path)
    canonical = install / "canonical"
    canonical.mkdir(parents=True, exist_ok=True)
    (canonical / "review_lanes.yml").write_text("lanes: []\n", encoding="utf-8")

    resolved = round_table.registry_for(install)
    assert resolved.parent.name == "canonical", resolved


def test_a_detector_that_is_not_installed_reports_unrun_not_found(monkeypatch, tmp_path):
    """THE HALF THAT MATTERS MORE THAN THE COPYING.

    In a skills-only install none of the detector lanes can run -- they are
    `py -m core.gates.<module>` and that package is not there. An unrunnable detector used
    to render as [FOUND], so such an install would report FOUR FINDINGS WHERE THERE ARE
    NONE: the Interpreter's own lane, a value (could not run) displayed as another value's
    meaning (a defect), and the same shape as `not_applicable` drawn as 0% uptime.

    THE VERDICT STAYS FAIL-CLOSED and only the rendering changes -- a review whose
    detectors could not run is not a clean review, and weakening that would recreate the
    fail-open the three-state `status` exists to close.
    """
    clean, detail = round_table._run_detector("py -m core.gates.no_such_detector_at_all")

    assert clean is False, "still not clean -- fail-closed is the point"
    assert detail.startswith(round_table._UNRUNNABLE), detail
    assert "not installed here" in detail

    # AND THE RENDER IS DRIVEN WITH A REAL UNRUNNABLE DETECTOR, not a hand-built report.
    #
    # Two earlier attempts were wrong in instructive ways. The first mutated seats and left
    # `status` at "unchecked", so it never reached the branch it asserted on -- a report
    # constructed to match its own assertion. The second convened against a fake install and
    # expected the detectors to be missing, but pytest runs INSIDE this repo, so
    # `core.gates` is importable and the subprocesses genuinely ran and reported clean. The
    # skills-only condition was verified by hand from a clean working directory; it cannot
    # be reproduced from a test that has the package on its path without rewriting the
    # child environment. So the lane registry is replaced with one pointing at a module
    # that really does not exist, which exercises the same code path honestly.
    monkeypatch.setattr(
        round_table,
        "_lanes",
        lambda repo_root=None: [
            {
                "id": "a-lane-whose-detector-is-absent",
                "seat": "The Machinist",
                "question": "does an absent detector read as a finding?",
                "signature": "s",
                "detector": "py -m core.gates.no_such_detector_at_all",
            }
        ],
    )
    report = convene(run_detectors=True)
    assert report["status"] == "fail", "a review whose detectors could not run is not clean"
    assert all(
        seat.get("unrunnable") for seat in report["lanes"] if seat["kind"] == "detector"
    ), report["lanes"]
    rendered = round_table._render(report)
    assert "[UNRUN]" in rendered
    assert "[FOUND]" not in rendered, rendered
    assert "COULD NOT BE CHECKED" in rendered
    assert "Not findings" in rendered


def test_a_real_finding_still_reports_found(monkeypatch):
    """The other direction, and without it the fix would be indistinguishable from
    relabelling every failure as unrunnable."""
    monkeypatch.setattr(
        round_table,
        "_run_detector",
        lambda command, repo_root=None: (False, "found something real"),
    )
    # See test_the_table_stops_at_its_own_budget: all_seats=True keeps this independent of
    # whatever this process's own change set happens to be at test time.
    rendered = round_table._render(convene(run_detectors=True, all_seats=True))
    assert "[FOUND]" in rendered
    assert "found something" in rendered
    assert "[UNRUN]" not in rendered, rendered


# ── WO d0658106: the table is convened, not merely registered ──────────────────


def test_a_change_set_that_edits_the_table_is_flagged_as_self_review():
    """The table judging its own definition must say so.

    When the change set edits `canonical/review_lanes.yml` or this module, the lens and
    the subject are the same artifact -- a reviewer grading its own rubric. That is not a
    reason to skip the review, but leaving it unsaid lets the report be read as
    independent when it is not. The Grader-integrity seat refuses exactly this shape
    elsewhere; it has to hold when the seat is looking at itself.
    """
    report = convene(run_detectors=False, paths=["canonical/review_lanes.yml", "README.md"])

    assert report["self_review"] == ["canonical/review_lanes.yml"]
    rendered = round_table._render(report)
    assert "SELF-REVIEW" in rendered
    assert "canonical/review_lanes.yml" in rendered


def test_a_change_set_that_leaves_the_table_alone_is_not_flagged():
    """The negative case, without which the flag could be unconditional."""
    report = convene(run_detectors=False, paths=["core/work_orders/close.py"])

    assert report["self_review"] == []
    assert "SELF-REVIEW" not in round_table._render(report)


def test_the_reviewers_reviewer_abstains_rather_than_passing_vacuously():
    """The one seat with no input on a first pass must not read as a lane with no issues.

    It audits other seats' findings, and on a first convening there are none. Asking the
    question would put an unanswerable lane in front of a reader; answering it would be a
    pass over an empty set. "Looked and found nothing" and "had nothing to look at" are
    different answers, and only one of them is reassuring.
    """
    report = convene(run_detectors=False, all_seats=True)

    seat = next(ln for ln in report["lanes"] if ln["lane"] == "reviewer-s-reviewer")
    assert seat.get("abstained") is True
    assert "no prior verdict" in seat.get("abstained_why", "")

    # And it is NOT counted among the questions a person still owes an answer to.
    assert "reviewer-s-reviewer" not in report["awaiting_judgment"]
    assert "reviewer-s-reviewer" in report["abstained"]

    rendered = round_table._render(report)
    assert "ABSTAINED" in rendered


def test_the_reviewers_reviewer_takes_its_seat_once_there_are_findings():
    """The abstention is conditional on having nothing to re-check, not permanent.

    Without this, `abstained = True` hardcoded would satisfy the test above forever and
    the seat would never sit -- a lane that can only abstain is a lane that was removed.
    """
    report = convene(
        run_detectors=False,
        all_seats=True,
        prior_findings=[{"title": "a finding from the previous pass"}],
    )

    seat = next(ln for ln in report["lanes"] if ln["lane"] == "reviewer-s-reviewer")
    assert not seat.get("abstained"), "with a prior finding to re-check, the seat must sit"
    assert "reviewer-s-reviewer" in report["awaiting_judgment"]


def test_the_table_reports_its_own_reach_rather_than_hanging_it_on_a_lane():
    """Attribution reach qualifies the TABLE, and used to ride on branch-freshness.

    `attribution_reach()` counts how many open work orders declare a module boundary an
    edit can be attributed to. It was attached to the `a-branch-behind-its-base` lane,
    whose question is how many commits behind its base a branch is -- a number it
    qualifies in no way. An honestly computed value reported against the wrong question is
    the Observability seat's own signature, and it was on this module.
    """
    report = convene(run_detectors=False, all_seats=True)

    assert "attribution_reach" in report, "the table's reach belongs to the table"
    for lane in report["lanes"]:
        assert (
            "attribution_reach" not in lane
        ), f"{lane['lane']} carries a reach number that says nothing about its question"


def test_the_verdict_records_which_lanes_were_convened(tmp_path, monkeypatch):
    """verify() must convene the table, and the verdict must name what it convened.

    THE DEFECT: `convene()` had two callers, its own CLI and its own test. A verdict
    carried scores and named no lens, so one produced against the whole bench and one
    produced with the table never opened were indistinguishable to `independent_review`.

    Driven through the REAL `verify_work_order` with canned graders rather than asserted
    against the source text -- a grep for `convene(` would pass on a call that raises and
    is swallowed, which is the failure mode most likely to actually happen here.
    """
    import uuid as _uuid

    from tests.unit.test_verify_authority_gate import (
        _make_db,
        _make_git_repo,
        _patch_db,
        _seed_wo,
    )

    monkeypatch.setenv("DREAM_STUDIO_VERIFY_MOCK", "1")
    repo = _make_git_repo(tmp_path, ["chore: unrelated"])
    db_path = _make_db(tmp_path)
    wo_id = str(_uuid.uuid4())
    _seed_wo(db_path, work_order_id=wo_id, title="WO-TABLE - x", ac="SQL-CHECK: SELECT 1")
    monkeypatch.setattr("core.work_orders.verify_git._collect_git_commits", lambda *a, **k: None)

    with _patch_db(db_path):
        from core.work_orders.verify import verify_work_order

        result = verify_work_order(
            work_order_id=wo_id,
            source_root=repo,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
        )

    table = result.get("round_table")
    assert table is not None, "the verdict must carry a round-table section, never omit it"
    assert table.get("seats"), (
        "verify convened no lane. A verdict with no lens is a score with no provenance, "
        f"and independent_review now refuses it. Section was: {table}"
    )
    seat = table["seats"][0]
    assert {"seat", "lane", "kind"} <= set(seat), f"a recorded seat must be identifiable: {seat}"
    assert table.get("status") in {"pass", "fail", "unchecked", "unavailable"}


def test_an_attestation_declares_that_it_convened_nothing(tmp_path, monkeypatch):
    """The sibling path, which convenes no table ON PURPOSE.

    `ds work-order attest` is a person certifying work with no machine-traceable
    evidence -- there is no diff for a lane to be relevant to. But a MISSING key would be
    indistinguishable from a verdict written before the table existed, and the close gate
    has to tell those apart. The absence is declared rather than left blank.
    """
    import json as _json
    import uuid as _uuid

    from tests.unit.test_verify_authority_gate import _make_db, _make_git_repo, _patch_db, _seed_wo

    repo = _make_git_repo(tmp_path, ["chore: unrelated"])
    db_path = _make_db(tmp_path)
    wo_id = str(_uuid.uuid4())
    _seed_wo(db_path, work_order_id=wo_id, title="WO-ATTEST - x", ac=None)

    with _patch_db(db_path):
        from core.work_orders.artifacts import get_wo_artifact
        from core.work_orders.verify import attest_work_order

        out = attest_work_order(
            work_order_id=wo_id,
            reason="design-only work, verified by hand",
            source_root=repo,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
        )
        assert out["ok"], out
        stored = _json.loads(get_wo_artifact(wo_id, "review_verdict", db_path=db_path))

    assert stored["round_table"]["status"] == "not_convened"
    assert stored["round_table"]["seats"] == []
    assert "attestation" in stored["round_table"]["why"]


def test_no_lane_asks_more_than_its_enforcement_answers():
    """A detector's question must not be wider than the detector, silently.

    Rule `detector-lane-declares-what-it-leaves-undecided`. Every detector lane in the
    real registry states what its check does not decide (`defers`, possibly empty), and
    the registry gate accepts the registry as it stands. This test was deleted in #752
    together with the lane it was written against, and the rule kept naming it for weeks
    because the rule-enforcement gate resolved only the file, never the test.
    """
    from core.gates import review_lane_registry as reg

    lanes = yaml.safe_load(
        (REPO_ROOT / "canonical" / "review_lanes.yml").read_text(encoding="utf-8")
    )["lanes"]
    detectors = [ln for ln in lanes if "detector" in ln]
    assert detectors, "no detector lanes found -- the fixture is wrong, not the registry"

    for lane in detectors:
        assert "defers" in lane, f"{lane['id']} runs a check and does not say what it leaves out"
        assert isinstance(lane["defers"], list), lane["id"]

    errors = reg.validate_lanes(lanes, closed_seats=reg.SEATS)
    assert not [e for e in errors if "defers" in e], errors


def _detector_lane(**extra):
    lane = {
        "id": "a-detector-lane",
        "seat": "Chair and verdict owner",
        "model": "sonnet",
        "question": "A question long enough to clear the forty character minimum.",
        "signature": "A signature long enough to clear the forty character minimum.",
        "precedent": "A precedent long enough to clear the forty character minimum.",
        "measurement": "A measurement long enough to clear the forty character minimum.",
        "detector": "py -m core.gates.shipped_artifact_hygiene",
    }
    lane.update(extra)
    return lane


def test_a_detector_lane_must_declare_what_it_defers_and_an_empty_list_is_a_claim():
    """The mechanism the rule rests on, driven directly: an absent `defers` is refused,
    a non-list is refused, and `defers: []` -- the positive claim that the check decides
    the whole question -- is accepted. Without the first, "nothing deferred" and "nobody
    considered it" look the same."""
    from core.gates import review_lane_registry as reg

    def errors_for(lane):
        return [e for e in reg.validate_lanes([lane], closed_seats=reg.SEATS) if "defers" in e]

    assert errors_for(_detector_lane()), "a detector lane with no `defers` was accepted"
    assert errors_for(_detector_lane(defers="the sync half")), "a non-list `defers` was accepted"
    assert errors_for(_detector_lane(defers=[])) == []
    assert errors_for(_detector_lane(defers=["whether anyone asked it to sync"])) == []


def test_the_deferred_half_is_printed_beside_the_clean_mark():
    """A declaration nobody renders is a comment.

    The whole point is that a reviewer reading a `clean` detector lane is told, right
    there, what that clean mark does not cover -- so it is printed even when the lane is
    clean, which is the only case where the omission would mislead.
    """
    report = convene(run_detectors=False, all_seats=True)
    rendered = round_table._render(report)

    assert "NOT DECIDED HERE:" in rendered

    # Repointed from `a-branch-behind-its-base`, whose detector was the
    # branch-freshness gate -- one of thirteen bookkeeping gates removed
    # 2026-09-21, which took its lane with it. The PROPERTY is unchanged and is
    # what this test is for: any lane carrying a `defers` declaration must have
    # it rendered, so a reviewer reading a clean mark is told what it does not
    # cover. Asserted against whichever lane carries one rather than a hardcoded
    # id, so the next lane removal does not silently delete the coverage.
    deferring = [ln for ln in report["lanes"] if ln.get("defers")]
    assert deferring, "no lane declares what it defers; the rendering below is untestable"
    for lane in deferring:
        for declaration in lane["defers"]:
            head = declaration.split("--")[0].strip()[:24]
            assert head in rendered, f"{lane['lane']} declares {head!r} and nothing renders it"


# ── WO d0658106: the abstention is conditional END TO END, not at the signature ──
#
# The first version of this work order added `prior_findings` to convene() and made the
# Reviewer's-reviewer seat abstain without it. Nothing in production ever supplied it, so
# the seat abstained on every real run -- a conditional whose condition only a unit test
# could satisfy. Its own close caught that and refused: "the same mechanism-with-no-caller
# shape task 1 was written to end". These two tests are what stop it recurring.


def _seed_verdict_with_findings(wo_id, db_path, project_root):
    """Store a prior verdict carrying findings, the way a real first pass would."""
    import json as _json

    from core.work_orders.artifacts import set_wo_artifact

    verdict = {
        "work_order_id": wo_id,
        "passed": False,
        "summary": "a previous review that found things",
        "gaps": [{"title": "a gap the last pass filed", "category": "correctness"}],
        "unfiled_findings": [{"title": "a finding admission refused", "gap_key": "k"}],
    }
    set_wo_artifact(
        wo_id,
        "review_verdict",
        _json.dumps(verdict),
        db_path=db_path,
        generator="ds work-order verify",
        project_root=project_root,
    )


def test_verify_hands_the_prior_verdicts_findings_to_the_table(tmp_path, monkeypatch):
    """The wiring itself: what verify reads must reach convene(), not stop at the reader.

    Asserted on the kwarg convene actually receives. A test that only called
    `prior_verdict_findings` directly would pass while verify went on calling
    `convene(run_detectors=True)` with nothing -- which is precisely the state the close
    refused.
    """
    import uuid as _uuid

    from tests.unit.test_verify_authority_gate import (
        _make_db,
        _make_git_repo,
        _patch_db,
        _seed_wo,
    )

    monkeypatch.setenv("DREAM_STUDIO_VERIFY_MOCK", "1")
    repo = _make_git_repo(tmp_path, ["chore: unrelated"])
    db_path = _make_db(tmp_path)
    wo_id = str(_uuid.uuid4())
    _seed_wo(db_path, work_order_id=wo_id, title="WO-PRIOR - x", ac="SQL-CHECK: SELECT 1")
    monkeypatch.setattr("core.work_orders.verify_git._collect_git_commits", lambda *a, **k: None)

    seen = {}

    def _spy(**kwargs):
        seen.update(kwargs)
        return {"status": "pass", "lanes": [], "selected_by_scope": False}

    monkeypatch.setattr(round_table, "convene", _spy)

    with _patch_db(db_path):
        _seed_verdict_with_findings(wo_id, db_path, repo)

        from core.work_orders.verify import verify_work_order

        verify_work_order(
            work_order_id=wo_id,
            source_root=repo,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
        )

    assert "prior_findings" in seen, (
        "verify convened the table without passing prior findings, so the "
        "Reviewer's-reviewer seat can only ever abstain"
    )
    assert seen["prior_findings"], (
        f"verify passed an empty finding set despite a stored verdict carrying two: "
        f"{seen['prior_findings']!r}"
    )
    titles = {f.get("title") for f in seen["prior_findings"]}
    assert "a gap the last pass filed" in titles
    assert "a finding admission refused" in titles, (
        "unfiled findings are claims the last review made too, and are exactly the ones "
        "most likely to have been wrong"
    )


def test_the_reviewers_reviewer_sits_on_the_second_verify_pass(tmp_path, monkeypatch):
    """End to end through the real convene(): abstains with no prior verdict, sits with one.

    Both directions in one test on purpose. A permanently-abstaining seat passes any test
    that only checks the first pass, and a permanently-sitting one passes any test that
    only checks the second.
    """
    import json as _json
    import uuid as _uuid

    from core.work_orders.artifacts import get_wo_artifact
    from tests.unit.test_verify_authority_gate import (
        _make_db,
        _make_git_repo,
        _patch_db,
        _seed_wo,
    )

    monkeypatch.setenv("DREAM_STUDIO_VERIFY_MOCK", "1")
    repo = _make_git_repo(tmp_path, ["chore: unrelated"])
    db_path = _make_db(tmp_path)
    monkeypatch.setattr("core.work_orders.verify_git._collect_git_commits", lambda *a, **k: None)

    def _abstained_after_verify(wo_id):
        from core.work_orders.verify import verify_work_order

        result = verify_work_order(
            work_order_id=wo_id,
            source_root=repo,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
        )
        return (result.get("round_table") or {}).get("abstained") or []

    with _patch_db(db_path):
        first = str(_uuid.uuid4())
        _seed_wo(db_path, work_order_id=first, title="WO-FIRST - x", ac="SQL-CHECK: SELECT 1")
        assert "reviewer-s-reviewer" in _abstained_after_verify(
            first
        ), "with no prior verdict the seat has nothing to re-check and must abstain"

        second = str(_uuid.uuid4())
        _seed_wo(db_path, work_order_id=second, title="WO-SECOND - x", ac="SQL-CHECK: SELECT 1")
        _seed_verdict_with_findings(second, db_path, repo)
        assert "reviewer-s-reviewer" not in _abstained_after_verify(second), (
            "a prior verdict carrying findings exists, so the seat must sit and re-check "
            "them rather than abstain"
        )


def test_the_table_convenes_against_the_work_orders_own_repo_root(tmp_path):
    """Where the lanes live and which tree they judge are two questions.

    WO d0658106's own review found verify convening against the Dream Studio repository's
    branch diff for work orders delivering elsewhere -- lanes selected by relevance to the
    wrong change set, detectors run over the wrong tree. The first fix passed the work
    order's root as `repo_root` and broke it the other way: a target repository has no
    `canonical/review_lanes.yml`, so the whole table came back `unavailable` and
    `independent_review` refused every verdict. A test caught that within a minute.

    Both directions are held here, because collapsing the two roots fails whichever one
    loses and neither failure is visible from the other's test.
    """
    foreign = tmp_path / "target-repo"
    (foreign / "src").mkdir(parents=True)
    (foreign / "src" / "thing.py").write_text("x = 1\n", encoding="utf-8")

    # Registry from THIS repo, change set from the foreign tree.
    report = convene(run_detectors=False, change_root=foreign)

    assert report["lanes"], (
        "the table came back empty when the change set lived elsewhere; the registry must "
        "still be read from the Dream Studio tree"
    )
    assert report["status"] == "unchecked", report["status"]

    # And the default still works for a caller reviewing this repository.
    here = convene(run_detectors=False)
    assert here["lanes"], "the no-argument path must keep working"


def test_a_change_root_without_a_registry_does_not_silence_the_table(tmp_path):
    """The failure mode the first fix introduced, pinned so it cannot return.

    Passing a registry-less tree as `repo_root` raises, which is correct -- a convening
    with no lanes is not a clean review. What must not happen is that a caller reaches
    that state merely by naming which tree holds the diff.
    """
    bare = tmp_path / "no-registry"
    bare.mkdir()

    # As the CHANGE root: fine, lanes still come from here.
    assert convene(run_detectors=False, change_root=bare)["lanes"]

    # As the REGISTRY root: still raises, because that is a different claim. A MISSING
    # registry raises FileNotFoundError and a present-but-empty one raises ValueError --
    # two states the table deliberately keeps apart, and either is the right answer here.
    with pytest.raises((FileNotFoundError, ValueError)):
        convene(run_detectors=False, repo_root=bare)


# ── scope matching: gitwildmatch via pathspec, not stdlib fnmatch ───────────
#
# `lane_is_relevant` used to hand-roll a `**` approximation on top of `fnmatch`, which has
# no real concept of recursive directory globbing. The one shape that got a hand patch
# (a leading `**/x` also matching a top-level `x`) was never the only gap: `fnmatch`'s `*`
# happens to cross `/` in its translated regex, which papered over most trailing-wildcard
# cases by ACCIDENT while never correctly handling a `**` representing ZERO intervening
# directories, and while never correctly anchoring a bare `X/**` to the repo root the way
# a real `.gitignore` pattern does. Both are fixed by matching with `pathspec`'s
# `gitwildmatch` backend -- the same engine git itself uses -- instead of hand-patching a
# third special case onto a matcher that was never built for this.


def _real_lane_scope() -> dict[str, list[str]]:
    """Every real lane's own `scope` list, straight from the generated registry -- not a
    second, hand-copied list that can only drift from it."""
    data = yaml.safe_load(
        (REPO_ROOT / "canonical" / "review_lanes.yml").read_text(encoding="utf-8")
    )
    return {lane["id"]: lane["scope"] for lane in data["lanes"] if lane.get("scope")}


def _old_fnmatch_lane_is_relevant(patterns: list[str], paths: list[str]) -> bool:
    """The REPLACED algorithm, reproduced exactly (not imported -- it no longer exists in
    `core.gates.round_table`), so the regression test below can show its own work rather
    than asserting the new behavior in isolation and asking a reader to trust that it used
    to be different."""
    for pattern in patterns:
        for path in paths:
            if fnmatch(path, pattern) or fnmatch(path, f"*/{pattern}"):
                return True
            if pattern.startswith("**/") and fnmatch(path, pattern[3:]):
                return True
    return False


# One worked (match_path, no_match_path) pair per distinct pattern string actually used in
# canonical/review_lanes.yml today. Keyed by pattern rather than by lane so the same pair
# covers a pattern wherever it recurs across lanes (`.github/workflows/**` alone seats four).
# `test_every_real_lane_pattern_has_worked_examples` fails loudly, naming the pattern, if the
# registry ever grows one this table does not cover -- the exhaustiveness is enforced, not
# assumed.
_PATTERN_EXAMPLES: dict[str, tuple[str, str]] = {
    ".github/workflows/**": (".github/workflows/ci.yml", "hooks/run.sh"),
    "canonical/workflows/**": ("canonical/workflows/README.md", ".github/workflows/ci.yml"),
    "core/gates/**": ("core/gates/__init__.py", "core/event_store/__init__.py"),
    # Anchored to the REPO-ROOT hooks/ directory (deployment hook scripts) -- the old
    # fnmatch-based matcher also fired this lane for an unrelated nested directory that
    # merely happened to share the final path segment name "hooks" (see
    # test_an_anchored_pattern_no_longer_reaches_an_unrelated_same_named_directory below).
    "hooks/**": ("hooks/run.sh", "runtime/hooks/enqueue.py"),
    "runtime/hooks/**": ("runtime/hooks/enqueue.py", "hooks/run.sh"),
    "**/*.env*": ("config/.env.production", "config/env_config.py"),
    "**/secret*": ("core/gates/secret_scan.py", "core/gates/round_table.py"),
    "**/*credential*": ("core/gates/credential_patterns.py", "core/gates/round_table.py"),
    "requirements*.txt": ("requirements.txt", "requirements.lock"),
    "**/*.lock": ("requirements.lock", "requirements.txt"),
    "package.json": (
        "canonical/skills/domains/modes/power-platform/scripts/package.json",
        "pyproject.toml",
    ),
    "pyproject.toml": ("pyproject.toml", "requirements.txt"),
    "**/uv.lock": ("projections/frontend/uv.lock", "requirements.lock"),
    "*.tf": ("infra/main.tf", "infra/main.tf.bak"),
    "*.tfvars": ("infra/terraform.tfvars", "infra/main.tf"),
    "**/terraform/**": (
        "canonical/skills/infra/modes/terraform/SKILL.md",
        "canonical/skills/infra/modes/kubernetes-expert/SKILL.md",
    ),
    "**/*iam*": ("infra/iam-role.json", "infra/network-policy.json"),
    "**/k8s/**": ("deploy/k8s/service.yaml", "deploy/ecs/service.yaml"),
    "**/helm/**": ("deploy/helm/Chart.yaml", "deploy/k8s/service.yaml"),
    "**/kustomize/**": ("deploy/kustomize/base/kustomization.yaml", "deploy/helm/Chart.yaml"),
    "**/charts/**": ("deploy/charts/myapp/Chart.yaml", "deploy/helm/values.yaml"),
    "**/zarf*": ("uds/zarf.yaml", "uds/chart/values.yaml"),
    "**/.released_version": (
        "core/event_store/migrations/.released_version",
        "core/event_store/migrations/144_wo_artifacts.sql",
    ),
    "**/version*": ("core/health/version.py", "core/health/release.py"),
    # Case-sensitive, deliberately: see test_release_pattern_case_sensitivity_is_now_platform_consistent.
    "CHANGELOG.md": ("CHANGELOG.md", "canonical/skills/core/modes/think/changelog.md"),
    "**/migrations/**": ("core/event_store/migrations/README.md", "core/event_store/__init__.py"),
    "**/*.sql": (
        "core/event_store/migrations/144_wo_artifacts.sql",
        "core/event_store/migrations/README.md",
    ),
    "core/event_store/**": ("core/event_store/__init__.py", "core/gates/round_table.py"),
    "**/*.css": (
        "projections/frontend/static/dashboard.css",
        "projections/frontend/static/dashboard.js",
    ),
    "**/*.scss": (
        "projections/frontend/static/dashboard.scss",
        "projections/frontend/static/dashboard.css",
    ),
    "**/*.tsx": ("projections/frontend/src/App.tsx", "projections/frontend/static/dashboard.js"),
    "**/*.jsx": ("projections/frontend/src/App.jsx", "projections/frontend/static/dashboard.js"),
    # Anchored to the REPO-ROOT docs/ directory -- the old matcher also fired this lane (and
    # governance-canon-and-board, docs-style-and-attribution below) for a per-skill "docs"
    # subdirectory nested under canonical/skills/, unrelated to the top-level docs.
    "docs/**": ("docs/CLI.md", "canonical/skills/workflow/docs/contracts/workflow-contract.md"),
    "*.md": ("AGENTS.md", "core/gates/round_table.py"),
    "**/*.html": (
        "projections/frontend/dashboard.html",
        "projections/frontend/static/dashboard.js",
    ),
    "**/*.vue": ("projections/frontend/src/App.vue", "projections/frontend/src/App.tsx"),
    "**/*.ts": ("canonical/skills/setup/skill.ts", "canonical/skills/setup/skill.tsx"),
    "**/*.js": (
        "projections/frontend/static/dashboard.js",
        "projections/frontend/static/dashboard.css",
    ),
    "interfaces/cli/**": ("interfaces/cli/ds.py", "interfaces/api/README.md"),
    "**/*runbook*": (
        "canonical/skills/release/modes/pre-launch/templates/deployment-runbook.md",
        "canonical/skills/release/modes/pre-launch/templates/checklist.md",
    ),
    "docs/operations/**": ("docs/operations/gates.md", "docs/architecture/contract-atlas.md"),
    "core/config/catalog.py": ("core/config/catalog.py", "core/config/paths.py"),
    "core/skills/**": ("core/skills/queries.py", "core/gates/round_table.py"),
    "integrations/compiler/**": (
        "integrations/compiler/claude_code.py",
        "integrations/installer/claude_code_installer.py",
    ),
    "integrations/installer/**": (
        "integrations/installer/claude_code_installer.py",
        "integrations/compiler/claude_code.py",
    ),
    "integrations/targets/**": (
        "integrations/targets/registry.py",
        "integrations/compiler/claude_code.py",
    ),
    # Anchored to the REPO-ROOT canonical/ directory -- the old matcher also fired this lane
    # for tests/unit/canonical/ (a test-fixture directory) and docs/canonical/ (JSON schema
    # exports), neither of which is the governance surface this lane means.
    "canonical/**": ("canonical/rules.yml", "tests/unit/canonical/test_types.py"),
    "**/*.md": ("AGENTS.md", "core/gates/round_table.py"),
    ".github/actions/**": (".github/actions/setup/action.yml", ".github/workflows/ci.yml"),
    ".gitlab-ci.yml": (".gitlab-ci.yml", "docs/gitlab-ci.yml"),
    ".circleci/**": (".circleci/config.yml", ".github/workflows/ci.yml"),
    "azure-pipelines*.yml": ("azure-pipelines-prod.yml", "docs/azure-pipelines.md"),
    "/Jenkinsfile*": ("Jenkinsfile.prod", "docs/Jenkinsfile.md"),
    "**/*oidc*": ("core/auth/oidc_client.py", "core/auth/session.py"),
    "**/*trust*": ("infra/trust-policy.json", "infra/access-policy.json"),
    "**/*token*": ("core/auth/token_store.py", "core/auth/session.py"),
    "**/*key*": ("core/security/api_keys.py", "core/security/session.py"),
    "**/*session*": ("core/security/session.py", "core/security/api_keys.py"),
    "**/.env*": (".env.example", "docs/environment.md"),
    "**/*compose*": ("docker-compose.yml", "Dockerfile"),
    "**/auth/**": ("core/auth/session.py", "core/gates/round_table.py"),
    "**/*.py": ("core/gates/round_table.py", "core/gates/round_table.md"),
    "**/*.go": ("tools/cmd/main.go", "tools/cmd/main.py"),
    "**/*.sh": ("scripts/install.sh", "scripts/install.ps1"),
    "**/*.ps1": ("scripts/install.ps1", "scripts/install.sh"),
    "**/*rule*": ("config/deny_rules.yaml", "config/limits.yaml"),
    "**/*deny*": ("config/deny_rules.yaml", "config/allow_rules.yaml"),
    "**/*policy*": ("policy/deny.json", "config/limits.yaml"),
    "**/*.rego": ("policy/allow.rego", "policy/allow.json"),
    "**/*role*": ("core/security/roles.py", "core/security/session.py"),
    "**/*permission*": ("core/security/permissions.py", "core/security/session.py"),
    "**/*audit*": ("core/events/audit_log.py", "core/events/round_table.py"),
    "**/*logging*": ("core/observability/logging_config.py", "core/observability/metrics.py"),
}


def test_incident_lanes_are_registered_under_existing_seats():
    lanes = {lane["id"]: lane for lane in round_table._lanes()}
    expected = {
        "untrusted-code-with-credentials": "Access and reach",
        "credential-lifetime-and-blast-radius": "Access and reach",
        "input-reaching-a-dangerous-call": "Boundary semantics",
        "a-check-that-fails-open": "Boundary semantics",
        "misuse-that-leaves-no-record": "Boundary semantics",
    }
    for lane_id, seat in expected.items():
        lane = lanes[lane_id]
        assert lane["seat"] == seat
        assert lane["judgment"] is True
        assert lane["scope"]
        assert lane["method_requirements"]
        precedent = lane["precedent"].lower()
        assert "process draft" in precedent
        assert any(
            marker in precedent
            for marker in (
                "not been checked",
                "not verified",
                "external",
                "not been independently checked",
            )
        )


def test_incident_lanes_fire_only_for_relevant_changes():
    relevant = {
        "untrusted-code-with-credentials": ".github/workflows/ci.yml",
        "credential-lifetime-and-blast-radius": "core/auth/token_store.py",
        "input-reaching-a-dangerous-call": "core/work_orders/project_roots.py",
        "a-check-that-fails-open": "core/work_orders/project_roots.py",
        "misuse-that-leaves-no-record": "core/events/audit_log.py",
    }
    for lane_id, path in relevant.items():
        report = round_table.convene(run_detectors=False, paths=[path])
        assert lane_id in {lane["lane"] for lane in report["lanes"]}, lane_id

    unrelated = round_table.convene(
        run_detectors=False, paths=["projections/frontend/static/dashboard.css"]
    )
    selected = {lane["lane"] for lane in unrelated["lanes"]}
    assert not selected.intersection(relevant)


def test_incident_lanes_cover_policy_credentials_and_other_ci_runners():
    expected = {
        "config/deny_rules.yaml": {"a-check-that-fails-open"},
        "policy/deny.json": {"a-check-that-fails-open"},
        "policy/allow.rego": {"a-check-that-fails-open"},
        "core/security/api_keys.py": {
            "credential-lifetime-and-blast-radius",
            "misuse-that-leaves-no-record",
        },
        "core/security/session.py": {
            "credential-lifetime-and-blast-radius",
            "misuse-that-leaves-no-record",
        },
        ".env.example": {
            "credential-lifetime-and-blast-radius",
            "misuse-that-leaves-no-record",
        },
        "docker-compose.yml": {
            "credential-lifetime-and-blast-radius",
            "misuse-that-leaves-no-record",
        },
        ".gitlab-ci.yml": {"untrusted-code-with-credentials"},
        "Jenkinsfile": {"untrusted-code-with-credentials"},
        "infra/trust-policy.json": {"untrusted-code-with-credentials"},
    }
    for path, lanes in expected.items():
        report = round_table.convene(run_detectors=False, paths=[path])
        assert lanes <= {lane["lane"] for lane in report["lanes"]}, path


def test_every_real_lane_pattern_has_worked_examples():
    """Every scope pattern actually authored in the registry today has a worked
    (match, no-match) pair in `_PATTERN_EXAMPLES` above. A new pattern lands here
    un-covered -- this fails, naming it, rather than the parametrized test below
    silently iterating zero cases for it."""
    missing = sorted(
        {
            pattern
            for patterns in _real_lane_scope().values()
            for pattern in patterns
            if pattern not in _PATTERN_EXAMPLES
        }
    )
    assert not missing, (
        f"canonical/review_lanes.yml authored pattern(s) with no worked example: {missing}. "
        "Add a (match_path, no_match_path) pair to _PATTERN_EXAMPLES in this file."
    )


def _lane_pattern_cases() -> list[tuple[str, str, str, str]]:
    cases = []
    for lane_id, patterns in sorted(_real_lane_scope().items()):
        for pattern in patterns:
            match_path, no_match_path = _PATTERN_EXAMPLES.get(pattern, (None, None))
            if match_path is not None:
                cases.append((lane_id, pattern, match_path, no_match_path))
    return cases


@pytest.mark.parametrize(
    "lane_id, pattern, match_path, no_match_path",
    _lane_pattern_cases(),
    ids=[f"{c[0]}::{c[1]}" for c in _lane_pattern_cases()],
)
def test_every_real_lane_pattern_matches_and_rejects_as_authored(
    lane_id, pattern, match_path, no_match_path
):
    """Exhaustive, per-pattern coverage over every scope pattern actually authored for
    every one of the 26 real lanes today (14 carry a scope; 12 fire unconditionally --
    see test_every_scopeless_lane_fires_unconditionally below). A future change to the
    matcher that narrows or widens any one of these cannot pass silently: this is the
    regression lock the matcher swap itself has no other test for.
    """
    lane = {"scope": [pattern]}
    assert (
        round_table.lane_is_relevant(lane, [match_path]) is True
    ), f"lane {lane_id!r} pattern {pattern!r} should have matched {match_path!r}"
    assert (
        round_table.lane_is_relevant(lane, [no_match_path]) is False
    ), f"lane {lane_id!r} pattern {pattern!r} should NOT have matched {no_match_path!r}"


def test_every_scopeless_lane_fires_unconditionally():
    """The 12 lanes with no declared `scope` are not a gap in the table above -- absence of
    scope means always-relevant, preserved exactly across the matcher swap."""
    data = yaml.safe_load(
        (REPO_ROOT / "canonical" / "review_lanes.yml").read_text(encoding="utf-8")
    )
    scopeless = [lane for lane in data["lanes"] if not lane.get("scope")]
    assert len(scopeless) == 12, (
        f"expected 12 scopeless lanes, found {len(scopeless)} -- update this count and "
        "reconsider whether the newly-scoped lane needs _PATTERN_EXAMPLES coverage above."
    )
    for lane in scopeless:
        assert round_table.lane_is_relevant(lane, ["wherever/this/points.py"]) is True
        assert round_table.lane_is_relevant(lane, []) is True


# ── the motivating regression: a Helm chart nested under a package directory ────────────


def test_a_zero_directory_globstar_reaches_the_uds_chart_layout():
    """THE MOTIVATING CASE. A Helm chart does not always live at a fixed depth: it can sit
    directly under a package directory (`uds/chart/templates/deployment.yaml`, zero
    intervening directories) or nested further (`uds/some-service/chart/templates/x.yaml`).
    A lane meaning to cover "a chart/ directory anywhere under uds/" is authored as
    `uds/**/chart/**` -- gitignore's own `**` means "zero or more path segments", so one
    pattern reaches both depths.

    THE OLD fnmatch-BASED MATCHER COULD NOT: its translated regex requires an actual `/`
    character to stand in for each `**`, so `uds/**/chart/**` only ever matched when there
    was at least one real directory between `uds/` and `chart/` -- the deeper-nested shape
    worked by the same `*`-crosses-`/` accident documented at the top of this section, while
    the direct, zero-directory `uds/chart/` layout -- the actual motivating report -- fell
    through every one of the matcher's three checks and never fired the lane at all.
    """
    pattern = "uds/**/chart/**"
    zero_dir_path = "uds/chart/templates/deployment.yaml"
    nested_path = "uds/some-service/chart/templates/deployment.yaml"

    # The replaced algorithm, run directly against both shapes:
    assert _old_fnmatch_lane_is_relevant([pattern], [zero_dir_path]) is False, (
        "this is the gap the fix exists for -- if this starts passing, the fnmatch "
        "reference implementation above has drifted from what core.gates.round_table "
        "used to do, and no longer demonstrates the regression it is pinned to prove"
    )
    assert _old_fnmatch_lane_is_relevant([pattern], [nested_path]) is True, (
        "the deeper-nested shape worked under the old matcher too (by accident, not by "
        "correctly understanding **) -- only the zero-directory layout was the gap"
    )

    # The new matcher, run against both shapes: gitwildmatch understands ** as "zero or
    # more segments", so both the motivating zero-directory layout and the deeper-nested
    # one are reached by the same pattern.
    lane = {"scope": [pattern]}
    assert round_table.lane_is_relevant(lane, [zero_dir_path]) is True
    assert round_table.lane_is_relevant(lane, [nested_path]) is True


def test_an_anchored_pattern_no_longer_reaches_an_unrelated_same_named_directory():
    """The flip side of the fix, found auditing all 26 lanes' real patterns against every
    file actually tracked in this repository (not a hypothetical): the old matcher's `*`
    crossing `/` meant a bare `X/**` was never truly anchored, so `hooks/**` -- authored for
    the repo-ROOT `hooks/` directory (deployment hook scripts; `runtime/hooks/**` is a
    separate, deliberate entry right beside it for the runtime hook modules) -- ALSO fired
    for a same-named `hooks/` directory nested inside an unrelated packaged project
    template, which has nothing to do with this repo's own gate machinery.

    A narrowing, not a loss: the old match was never the author's intent, it was `fnmatch`
    conflating "anchored to the root" with "matches wherever this name recurs".
    """
    template_hooks_file = "packs/domains/templates/project-standards/hooks/lib/audit.py"

    assert (
        _old_fnmatch_lane_is_relevant(["hooks/**"], [template_hooks_file]) is True
    ), "the old matcher's over-match this test documents was expected to still reproduce"
    assert round_table.lane_is_relevant({"scope": ["hooks/**"]}, [template_hooks_file]) is False


def test_release_pattern_case_sensitivity_is_now_platform_consistent():
    """`fnmatch.fnmatch` case-folds via `os.path.normcase` -- case-INSENSITIVE on Windows,
    case-sensitive on POSIX. The old matcher's `**/version*` against the repo's own
    top-level `VERSION` file therefore depended on which OS ran it: it matched on a
    Windows dev machine and never reliably matched on the Linux/Mac CI legs this table
    also runs on. `fnmatchcase` -- explicitly case-sensitive regardless of OS -- shows what
    every platform other than Windows already got:
    """
    assert fnmatchcase("VERSION", "version*") is False

    # gitwildmatch is case-sensitive on every platform, same as real git pathspecs. This
    # does not newly break VERSION's coverage under this lane -- Linux/Mac CI already saw
    # exactly this miss; Windows now sees the same, deterministic answer they always did.
    assert round_table.lane_is_relevant({"scope": ["**/version*"]}, ["VERSION"]) is False
