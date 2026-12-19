"""Convene the round table over a change set, before it is pushed.

WHY THIS EXISTS. `canonical/review_lanes.yml` holds the questions a review is obliged to
ask, and `review_lane_registry` proves each one is answerable — but proving a lane is
answerable is not asking it. Some lanes are decided by a detector the pre-push chain
already runs; the rest are decided by JUDGMENT, and nothing surfaced those at the moment
a reviewer needed them. A registry nobody can convene is half a mechanism.

NO COUNT IS STATED HERE ON PURPOSE. This said "three of the six lanes" and was wrong
within a day of the registry growing — the Archivist's lane, on this module. The
registry is the count; a docstring restating it is a second source that can only drift.

So this prints the table: it RUNS the detector lanes and reports what they found, and it
puts the graded and declared lanes in front of the reviewer as questions to answer against
the diff. Operator instruction, 2026-09-09: "use the round table to review anything before
it is pushed."

NOT A GATE, on purpose. The detector lanes are already blocking gates in
`canonical/workflows/pre-push.yaml`; adding a second caller that fails the same way would be
two mechanisms for one rule, which is how they drift and the weaker one becomes the policy.
This is the review surface, and its exit code reflects only whether the detectors it ran
could be run and came back clean.

IT CANNOT ANSWER THE GRADED LANES, and does not pretend to. It names them, asks their
question, and says which fixture teaches the shape. A reviewer who skips them has skipped
them visibly, which is the whole difference from a question that lived in someone's head.
"""

from __future__ import annotations

import argparse
import json
import shlex
import os
import subprocess
import sys
from pathlib import Path
from time import monotonic

import pathspec
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Kept for callers that import it. The registry is resolved from the TARGET root instead,
#: so another project can carry its own lanes -- see `registry_for`.
REGISTRY = REPO_ROOT / "canonical" / "review_lanes.yml"


#: Where a shipped install keeps the registry, relative to the plugin root.
_SHIPPED_REGISTRY = ("review", "review_lanes.yml")


def registry_for(repo_root: Path | None = None) -> Path:
    """Where the lanes live for the tree being reviewed.

    Another project reviewing itself should be asked ITS questions, not this repo's, so the
    registry travels with the tree rather than with the convener.

    TWO LAYOUTS, because the convener now ships. In a source checkout the registry is
    `canonical/review_lanes.yml`; in a plugin install it is `review/review_lanes.yml`
    beside the shipped convener. The source layout is preferred when both exist, so a
    developer working in the repo is always asked the repo's live questions rather than a
    stale copy inside `dist/`.
    """
    root = repo_root or REPO_ROOT
    canonical = root / "canonical" / "review_lanes.yml"
    if canonical.is_file():
        return canonical
    shipped = root.joinpath(*_SHIPPED_REGISTRY)
    if shipped.is_file():
        return shipped
    # Neither exists: return the canonical path so the error names the conventional home.
    return canonical


#: Floor for the seat column. The real width is DERIVED per render, see `_seat_width`.
# The artifacts that define the table. A change set touching any of them is reviewed by
# the thing it changes.
_SELF = frozenset(
    {
        "canonical/review_lanes.yml",
        "core/gates/round_table.py",
        "scripts/seat_lanes_data.py",
        "core/gates/review_lane_registry.py",
        # How an answer is held and verified is part of the table's definition too: an
        # edit here changes what a recorded review means.
        "core/work_orders/review_answers.py",
        "core/gates/lane_sandbox.py",
        # How a project's own lanes merge into this table is part of the table's
        # definition too -- the marker-gated merge in _lanes() reads this module.
        "core/work_orders/project_review_lanes.py",
    }
)

_SEAT_WIDTH = 14


def _seat_width(report: dict) -> int:
    """Width of the seat column, measured from the seats actually being rendered.

    THE INTERPRETER'S SECOND LANE, FOUND ON THE CHANGE THAT ADDED THAT SEAT. This was
    `_SEAT_WIDTH = 14` under a comment reading "wide enough for the longest seat, so the
    table reads as a table" -- the intent stated in prose and enforced by nothing. Seating
    "The Interpreter" (15 characters) overflowed the column, shifting every question one
    space left, and nothing failed: a misaligned table still looks like a table, which is
    that lane's own signature -- the producer grew a vocabulary member and the far end
    rendered it wrong rather than refusing it.

    Derived, so the next seat cannot repeat it.
    """
    seats = [str(seat.get("seat", "")) for seat in report.get("lanes", [])]
    return max([_SEAT_WIDTH, *(len(seat) for seat in seats)])


#: Total wall clock the table may spend running detectors. Each is separately bounded at
#: 600s, and a per-item bound times a count is the very shape the Machinist watches for.
_TABLE_BUDGET_S = 900.0


def _load_lane_list(registry: Path) -> list[dict]:
    """One registry file's lanes, raising if it parses to zero.

    A PRESENT-BUT-EMPTY REGISTRY WAS THE ONE PATH WITH NO GUARD, and an independent
    reviewer walked straight through it: convene() returned `status: pass`, zero
    lanes, and "0 detector lane(s) clean" -- a clean review that asked nothing.
    The missing-file case already raises in `_lanes()`; the malformed-file case
    reported success. Both are the same thing, so both raise.
    """
    data = yaml.safe_load(registry.read_text(encoding="utf-8"))
    lanes = [lane for lane in (data or {}).get("lanes", []) if isinstance(lane, dict)]
    if not lanes:
        raise ValueError(
            f"the review-lane registry at {registry} parsed to zero lanes. A convening with"
            " no lanes is not a clean review -- it is a review that asked nothing, and"
            " reporting it as a pass is the failure every lane here exists to refuse."
        )
    return lanes


def _lanes(repo_root: Path | None = None) -> list[dict]:
    """The lanes to convene: the tree's own registry, optionally extended by its own
    `.ds-review-lanes.yml` marker (`core.work_orders.project_review_lanes`).

    THE MARKER IS THE OPT-IN, not the absence of a full registry. A tree with neither a
    full registry of its own NOR a marker keeps today's loud failure exactly -- a bare
    `--repo` pointed at an unrelated directory must still refuse rather than silently
    start reporting Dream Studio's own bench as if it knew something about that
    directory. Only a REAL marker file makes falling back to Dream Studio's own bench as
    a base meaningful, because only then has the tree explicitly asked to extend it.

    `mode: add` (the marker's own default) appends the tree's own lanes onto the base;
    `mode: replace` discards the base and uses only the tree's own -- same two modes
    `core.work_orders.review_rules`'s `.ds-review-rules.md` already established for
    review rules, applied here to lanes instead of prose.
    """
    from core.gates import review_lane_registry
    from core.work_orders import project_review_lanes

    effective_root = repo_root or REPO_ROOT
    registry = registry_for(repo_root)
    marker = project_review_lanes.marker_path(effective_root)

    if registry.is_file():
        base_lanes = _load_lane_list(registry)
    elif marker.is_file():
        ds_registry = registry_for(None)
        if not ds_registry.is_file():
            raise FileNotFoundError(f"no review-lane registry at {ds_registry} either")
        base_lanes = _load_lane_list(ds_registry)
    else:
        raise FileNotFoundError(
            f"no review-lane registry at {registry}. A convening with no lanes is not a"
            " clean review -- it is a review that asked nothing, so this raises rather than"
            " reporting an empty table."
        )

    if marker.is_file():
        # None only when the marker is absent (see project_review_lanes.load_and_validate's
        # own docstring); already confirmed present above, so this always unpacks.
        mode, project_lanes = project_review_lanes.load_and_validate(
            effective_root, reserved_seats=review_lane_registry.SEATS
        )
        lanes = (
            project_lanes
            if mode == project_review_lanes.MODE_REPLACE
            else [*base_lanes, *project_lanes]
        )
    else:
        lanes = base_lanes

    if not lanes:
        # Defensive, not load-bearing today: both _load_lane_list and load_and_validate
        # already refuse an empty lane list at their own source, so every reachable path
        # above already guarantees this. Kept as a backstop against a future change to
        # either of those loosening its own guarantee silently.
        raise ValueError(
            f"the merged review-lane list for {effective_root} is empty. A convening with"
            " no lanes is not a clean review -- it is a review that asked nothing, and"
            " reporting it as a pass is the failure every lane here exists to refuse."
        )
    return lanes


def _one_line(text: object) -> str:
    """A YAML folded block as a single line, for a report rather than a document."""
    return " ".join(str(text or "").split())


#: Prefix marking a detail as "this lane could not be checked" rather than "this lane found
#: something". Carried in the detail string so no call signature changes and every existing
#: caller keeps working; `convene` reads it to set the seat's state.
_UNRUNNABLE = "[unrunnable] "


def _module_missing(returncode: int, stream: str) -> bool:
    """Did the child fail because the detector is not installed?

    A missing module is Python exiting 1 with "No module named". Distinguishing it from a
    real finding is the whole point: in a skills-only install every detector is missing,
    and reporting four findings where there are none is the Interpreter's lane -- a value
    shown as another value's meaning.
    """
    lowered = stream.lower()
    return returncode != 0 and ("no module named" in lowered or "can't open file" in lowered)


def _run_detector(command: str, repo_root: Path | None = None) -> tuple[bool, str]:
    """Run a lane's detector. Returns ``(clean, last_meaningful_line)``.

    A detector that cannot be RUN is reported as a failure, not skipped: silence from a
    check that never ran is indistinguishable from a check that found nothing, which is the
    fail-open shape `core/gates/fail_open_probe.py` exists for.
    """
    argv = shlex.split(command)
    if argv and argv[0] in ("py", "python", "python3"):
        argv[0] = sys.executable

    # TELL THE DETECTOR WHICH TREE TO SCAN, but only when it is not this one -- a same-repo
    # convening is unchanged. A detector that does not accept the flag will exit non-zero on
    # an unrecognised argument, and that is reported as a lane that could not be pointed at
    # the target rather than as a clean lane. Dropping the flag and running anyway would
    # scan the convener's own install and call another project green.
    target = Path(repo_root) if repo_root else None
    retargeted = bool(target and target.resolve() != REPO_ROOT.resolve())
    if retargeted:
        argv += ["--repo-root", str(target)]
    try:
        proc = subprocess.run(  # noqa: S603 - argv from the registry, shell=False
            argv,
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"{_UNRUNNABLE}could not run ({type(exc).__name__}: {exc})"
    stream = (proc.stdout or "") + (proc.stderr or "")
    lines = [line.strip() for line in stream.splitlines() if line.strip()]
    if _module_missing(proc.returncode, stream):
        # NOT A FINDING. The detector is absent -- which is the normal state of a
        # skills-only install, where `core.gates` does not ship. Rendering it as FOUND
        # would report four defects where there are none.
        return False, (
            f"{_UNRUNNABLE}the detector module is not installed here, so this lane was not"
            " checked. A plugin install ships the registry and the convener; the detector"
            " packages live in the source repo."
        )
    if retargeted and _rejected_the_flag(stream):
        return False, (
            "could not be pointed at the target tree: this detector does not accept"
            " --repo-root, so running it would have scanned the convener's own install and"
            " reported that as this project's result. Parameterise the detector."
        )
    return proc.returncode == 0, (lines[-1] if lines else "(no output)")


def _rejected_the_flag(stream: str) -> bool:
    """Did the child refuse `--repo-root` rather than run and find something?

    argparse says "unrecognized arguments" and exits 2. Distinguishing that from a genuine
    finding matters: one is a defect in the lane and the other is a defect in the project,
    and reporting the first as the second sends someone hunting in the wrong tree.
    """
    lowered = stream.lower()
    return "unrecognized arguments" in lowered and "--repo-root" in lowered


def changed_paths(
    repo_root: Path | None = None, *, commit: str | None = None, base: str | None = None
) -> list[str]:
    """Repo-relative paths this change set touches.

    A recorded review refuses a failed git diff because it must know which paths are
    present in the reviewed image. An ordinary preview still returns [] if git cannot
    say; its caller convenes every lane for that unknown scope.
    """
    root = repo_root or REPO_ROOT
    if commit is not None:
        # A recorded review runs code from `commit`, so its lane selection must use
        # committed paths too. The ordinary preview below deliberately includes local
        # edits; using it for dispatch asks questions about files absent from the image.
        ref = base or os.environ.get("DREAM_STUDIO_BASE_REF", "origin/main")
        args = ["git", "diff", "--name-only", f"{ref}..{commit}" if base else f"{ref}...{commit}"]
        try:
            proc = subprocess.run(
                args,
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(f"cannot determine committed review paths: {exc}") from exc
        if proc.returncode == 0:
            return sorted({line.strip() for line in proc.stdout.splitlines() if line.strip()})
        raise RuntimeError(
            f"cannot determine committed review paths at {commit}: "
            f"git diff exited {proc.returncode}: {(proc.stderr or '').strip()}"
        )
    # THE BRANCH, NOT JUST THE WORKING TREE. Reading only uncommitted state meant a clean
    # checkout of a branch reported NO change set, and an untracked scratch file reported
    # the WRONG one -- an independent reviewer hid the Gate-integrity lane from a diff
    # touching three files under core/gates/ by leaving one unrelated note in the tree.
    # Every other gate here honours DREAM_STUDIO_BASE_REF; this one did not.
    base = os.environ.get("DREAM_STUDIO_BASE_REF", "origin/main")
    paths: set[str] = set()
    for args in (
        ["git", "diff", "--name-only", f"{base}...HEAD"],
        ["git", "diff", "--name-only", "HEAD"],
        ["git", "diff", "--name-only", "--cached"],
        ["git", "ls-files", "--others", "--exclude-standard"],
    ):
        try:
            proc = subprocess.run(
                args,
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        paths.update(line.strip() for line in (proc.stdout or "").splitlines() if line.strip())
    return sorted(paths)


def lane_is_relevant(lane: dict, paths: list[str]) -> bool:
    """Does this lane's scope match anything in the change set?

    A lane with no scope fires unconditionally. Absence means always-relevant, not forgotten --
    the cost of wrongly hiding a lane is a defect nobody was asked about, while the cost of
    wrongly showing one is a line of output, so the default leans toward showing.

    MATCHED WITH GITIGNORE SEMANTICS, not stdlib `fnmatch`. `fnmatch` has no real concept of
    `**` (recursive directory globbing) -- it is a single-segment wildcard engine wearing a
    multi-segment pattern's clothes, and a single `*` happens to also span `/` in its
    translated regex, which papers over the gap for some shapes and silently misauthors
    others. A lane scoped to `chart/**` was meant to mean "the chart directory at the repo
    root", but fnmatch's looseness ALSO matched `some/other/chart/**` wherever that
    directory name recurred -- an unanchored false positive, not a feature. A real Helm
    layout nests its chart under a package directory (`uds/chart/templates/deployment.yaml`),
    which an anchored `chart/**` was never going to reach either way; the fix for THAT shape
    is `**/chart/**` in the registry's own authored scope, and this function's job is to get
    `**` right so that authoring choice is the only thing left to get right.
    `pathspec.GitIgnoreSpec` is the same matcher `.gitignore` itself uses (it replicates
    git's actual handling, including edge cases where git's behavior differs from its own
    documentation -- see the class's own docstring): `**/x` matches a top-level `x` without
    a hand-patched fallback, `**` in the middle of a pattern matches zero or more path
    segments, and a bare `X/**` is anchored to the repo root rather than matching `X`
    wherever it recurs. Not `PathSpec.from_lines("gitwildmatch", ...)` -- that name is a
    deprecated backward-compat alias in pathspec >= 1.0 for the same underlying pattern
    class `GitIgnoreSpec` uses by default; this calls the current, non-deprecated entry
    point directly rather than the name its own deprecation warning says to stop using.
    """
    patterns = lane.get("scope") or []
    if not patterns:
        return True
    if not paths:
        return True
    spec = pathspec.GitIgnoreSpec.from_lines(patterns)
    return any(spec.match_file(path) for path in paths)


def convene(
    *,
    run_detectors: bool = True,
    repo_root: Path | None = None,
    seat: str | None = None,
    lane_id: str | None = None,
    all_seats: bool = False,
    paths: list[str] | None = None,
    prior_findings: list | None = None,
    change_root: Path | None = None,
) -> dict:
    """The table's report for a change set, in this tree or another.

    `seat` and `lane_id` convene one reviewer rather than the whole table. An unknown value
    RAISES with the valid set named: silently convening nothing for a typo would report a
    clean review of everything, which is the failure every lane here exists to refuse.

    LANES ARE SELECTED BY RELEVANCE TO THE CHANGE SET, per the standing directive that a
    capability fires when the diff makes it relevant. With 29 seats the unconditional
    listing is a wall nobody reads, and an unread review surface enforces nothing.

    `all_seats=True` convenes every lane regardless -- asking for the whole table directly
    must always be possible, because relevance is an inference about a diff and an operator
    who wants the full bench is not making an inference.

    TWO ROOTS, BECAUSE THEY ARE TWO QUESTIONS. `repo_root` says where the REGISTRY lives
    -- the Dream Studio tree, or an install shipping only `review/review_lanes.yml`.
    `change_root` says which working tree holds the CHANGE SET under review, and is where
    the detectors run. For a work order delivering into another repository these differ,
    and collapsing them breaks whichever one loses: pointing both at the target repo
    raises `no review-lane registry` and makes the whole table unavailable, while pointing
    both at Dream Studio selects lanes by relevance to the wrong diff and runs detectors
    over the wrong tree. `change_root` defaults to `repo_root`, so a caller reviewing this
    repository passes neither.

    `prior_findings` is the previous verdict's findings, which the Reviewer's-reviewer seat
    re-checks. Passing nothing is not passing an empty review: that seat ABSTAINS rather
    than reporting a lane with no objections, because "looked and found nothing" and "had
    nothing to look at" are different answers and only one of them is reassuring.
    """
    seats: list[dict] = []
    started = monotonic()
    lanes = _lanes(repo_root)
    _change_root = change_root if change_root is not None else repo_root
    # The same root _lanes() resolved the marker against (registry_for's own
    # `root = repo_root or REPO_ROOT` convention) -- a project's cached seat reviewer
    # lives beside the marker that declared it, not beside the change set under review,
    # which can be a different tree (see convene()'s own docstring on the two roots).
    _registry_root = repo_root or REPO_ROOT

    selected_by_scope = False
    if not all_seats and seat is None and lane_id is None:
        change_set = changed_paths(_change_root) if paths is None else paths
        relevant = [ln for ln in lanes if lane_is_relevant(ln, change_set)]
        # Narrowing to nothing is refused: an empty table reads as "no questions to ask", which is
        # the one answer a review must never give by accident.
        if relevant:
            selected_by_scope = len(relevant) < len(lanes)
            lanes = relevant

    if seat is not None:
        available = sorted({str(item.get("seat", "?")) for item in lanes})
        matched = [item for item in lanes if str(item.get("seat")) == seat]
        if not matched:
            raise KeyError(f"no seat {seat!r}. Seats at this table: {', '.join(available)}")
        lanes = matched
    if lane_id is not None:
        available = sorted({str(item.get("id", "?")) for item in lanes})
        matched = [item for item in lanes if str(item.get("id")) == lane_id]
        if not matched:
            raise KeyError(f"no lane {lane_id!r}. Lanes here: {', '.join(available)}")
        lanes = matched

    for lane in lanes:
        entry = {
            "seat": lane.get("seat", "?"),
            "lane": lane.get("id", "?"),
            "question": _one_line(lane.get("question")),
            "signature": _one_line(lane.get("signature")),
            # Carried through so the render can name it; absent on the seats that govern
            # review process itself, where inventing a standard would be decoration.
            "standards": list(lane.get("standards") or []),
            # WHAT THIS LANE'S CHECK DOES NOT DECIDE, in the lane's own words. A question
            # wider than its enforcement reports clean on ground it never examined: the
            # Merge-order steward asks "how far behind, AND did anyone ask it to sync" and
            # its detector counts commits. Declaring the remainder is the difference
            # between a narrow check and a broad claim resting on one.
            "defers": list(lane.get("defers") or []),
        }
        if lane.get("id") == "reviewer-s-reviewer" and not prior_findings:
            # THE ONE SEAT WITH NO INPUT ON A FIRST PASS. It audits other seats' findings,
            # and on a first convening there are none -- so asking the question would put a
            # lane in front of a reader that cannot be answered, and answering it would be
            # a pass over an empty set. It abstains, and says why.
            entry["abstained"] = True
            entry["abstained_why"] = (
                "no prior verdict for this work order, so there is no finding to re-check"
                " at HEAD -- this seat reports on the next pass, not this one"
            )
        if "detector" in lane:
            entry["kind"] = "detector"
            entry["command"] = lane["detector"]
            if run_detectors:
                # AN AGGREGATE BUDGET, which is the Machinist's own question asked of this
                # module: each detector is bounded at 600s, and nothing bounded the total.
                # The registry is authored rather than data-driven, so the count is small
                # today -- but "small today" is what the lane it convenes exists to refuse.
                if monotonic() - started > _TABLE_BUDGET_S:
                    entry["clean"] = False
                    entry["detail"] = (
                        f"not run: the table passed its {_TABLE_BUDGET_S:.0f}s budget"
                        " before reaching this lane"
                    )
                else:
                    clean, detail = _run_detector(lane["detector"], _change_root)
                    entry["clean"] = clean
                    entry["unrunnable"] = detail.startswith(_UNRUNNABLE)
                    entry["detail"] = detail.removeprefix(_UNRUNNABLE)
        elif "eval" in lane:
            entry["kind"] = "graded"
            entry["fixture"] = lane["eval"]
        else:
            entry["kind"] = "judgment"
            entry["why"] = _one_line(lane.get("why"))

        # THE SEAT NAMES THE REVIEWER THAT CAN ANSWER IT. Nineteen of the twenty-six lanes
        # have no detector and no eval, and this listing used to end at "N lane(s) need a
        # person" -- a specialist question handed to whoever happened to be reading. Each
        # seat now compiles to a subagent carrying its own lanes
        # (integrations/compiler/reviewers.py), so the question has somewhere to go.
        #
        # NAMED, NOT DISPATCHED. This is a process; dispatching a subagent is a harness
        # capability. The review skill convenes what this names, which is the Mode B
        # arrangement canonical/agents/README.md already describes.
        from integrations.compiler.reviewers import reviewer_for_seat

        entry["reviewer"] = reviewer_for_seat(entry["seat"], repo_root=_registry_root)
        seats.append(entry)

    detectors = [s for s in seats if s["kind"] == "detector"]
    unclean = [s for s in detectors if not s.get("clean")]

    # THREE STATES, BECAUSE "NOTHING RAN" IS NOT "NOTHING FOUND".
    #
    # The Warden's own lane, applied to this module and found on its first convening:
    # `status` was "pass" whenever no detector was unclean, and with `run_detectors=False`
    # no detector is anything -- so a caller reading only `status` saw a pass from a run
    # that checked nothing. Two sites decided "is this clean", and this one consulted a
    # subset of what the other needed.
    if not run_detectors:
        status = "unchecked"
    elif unclean:
        status = "fail"
    else:
        status = "pass"

    # THE TABLE JUDGING ITS OWN DEFINITION, declared rather than left for a reader to
    # notice. When the change set edits the registry or this module, the lens and the
    # subject are the same artifact -- a reviewer grading its own rubric. Not a reason to
    # skip the review; a reason nobody should read this report as independent.
    self_review = sorted(
        path for path in (changed_paths(_change_root) if paths is None else paths) if path in _SELF
    )

    # THE TABLE'S OWN REACH, at the table's level -- not hung on a lane. This number says
    # how many open work orders declare a boundary an edit can be attributed to; it
    # qualifies NOTHING about how far a branch is behind its base, which is the lane it
    # used to ride on. A value honestly computed and reported against the wrong question
    # is the Observability seat's own signature, found here on this module.
    try:
        from core.work_orders.admission import attribution_reach

        reach = attribution_reach()
    except Exception as exc:  # noqa: BLE001 - a report must not fail the table
        reach = {"status": "unknown", "reason": f"{type(exc).__name__}: {exc}"}

    return {
        "status": status,
        "lanes": seats,
        "self_review": self_review,
        "attribution_reach": reach,
        "abstained": [s["lane"] for s in seats if s.get("abstained")],
        "selected_by_scope": selected_by_scope,
        "detectors_run": len(detectors) if run_detectors else 0,
        "detectors_unclean": [s["lane"] for s in unclean] if run_detectors else [],
        # An abstaining seat is NOT awaiting a person: counting it would inflate the
        # outstanding-questions number with a question nobody can answer yet.
        "awaiting_judgment": [
            s["lane"] for s in seats if s["kind"] != "detector" and not s.get("abstained")
        ],
    }


def assignments(report: dict) -> list[dict]:
    """Group a convened table into one assignment per reviewer.

    THE HANDOFF THAT WAS MISSING. `convene()` names the reviewer each lane needs and stops
    there, deliberately -- a Python gate cannot dispatch a subagent. But "cannot dispatch"
    became "produces nothing a dispatcher could use": the caller held a flat list of 26
    lanes and had to regroup it by reviewer itself, which is a second place deciding which
    seat owns which question.

    So this returns the grouping and nothing else. It starts from `awaiting_judgment` --
    the report's own answer to "what is outstanding" -- rather than recomputing the
    condition, because a lane counted outstanding by one definition and dispatched by
    another is how a question gets asked twice or not at all.

    A lane whose seat has no compiled agent (the chair) is not an assignment. The caller
    holds those lanes: it IS the chair.
    """
    outstanding = set(report.get("awaiting_judgment") or [])
    by_reviewer: dict[str, dict] = {}
    unreviewed: dict[str, dict] = {}

    for entry in report.get("lanes") or []:
        lane = str(entry.get("lane", ""))
        if lane not in outstanding:
            continue
        reviewer = entry.get("reviewer")
        seat = str(entry.get("seat", "?"))
        if not reviewer:
            # A lane with no compiled reviewer keeps ITS OWN seat. It used to be filed
            # under the chair by default, and the chair's lanes are not gated -- so a seat
            # added before its agent was compiled would have been waved through as the
            # chair's business (the bench's boundary-semantics seat, round two).
            unreviewed.setdefault(seat, {"reviewer": None, "seat": seat, "lanes": []})[
                "lanes"
            ].append(lane)
            continue
        slot = by_reviewer.setdefault(
            str(reviewer), {"reviewer": str(reviewer), "seat": seat, "lanes": []}
        )
        slot["lanes"].append(lane)

    out = sorted(by_reviewer.values(), key=lambda a: str(a["reviewer"]))
    # Named, not hidden. These lanes are outstanding too, and a dispatcher that silently
    # dropped them would report every lane assigned while a seat's questions went nowhere.
    out += sorted(unreviewed.values(), key=lambda a: str(a["seat"]))
    for slot in out:
        slot["lanes"].sort()
    return out


def _render(report: dict) -> str:
    width = _seat_width(report)
    lines: list[str] = ["", "THE ROUND TABLE", ""]

    if report.get("self_review"):
        lines += [
            "  SELF-REVIEW: this change set edits the table itself"
            f" ({', '.join(report['self_review'])}).",
            "  The lens and the subject are the same artifact; read this report as the"
            " author's, not as independent.",
            "",
        ]

    reach = report.get("attribution_reach") or {}
    if reach.get("status") == "computed":
        lines += [
            f"  Table reach: {reach['with_boundary']} of {reach['open_work_orders']} open"
            " work order(s) declare a module boundary an edit can be attributed to;"
            " the rest are UNKNOWN, not judged.",
            "",
        ]

    for seat in report["lanes"]:
        if seat["kind"] != "detector":
            continue
        # THREE MARKS, BECAUSE "NOT RUN" IS NOT "FOUND SOMETHING". Under
        # `--no-detectors` no lane has a `clean` key at all, and a two-way ternary rendered
        # every unrun detector as FOUND -- a reader saw four findings in a listing that
        # checked nothing. That is the Interpreter's own lane on this renderer: a value
        # (absent) displayed as another value's meaning (a finding), the same shape as
        # `not_applicable` drawn as 0% uptime.
        if "clean" not in seat:
            mark = "  -  "
        elif seat["clean"]:
            mark = "clean"
        elif seat.get("unrunnable"):
            # A FOURTH MARK, because "could not be checked" is not "found something". In a
            # skills-only install every detector is absent, and FOUND would report four
            # defects where there are none.
            mark = "UNRUN"
        else:
            mark = "FOUND"
        lines.append(f"  [{mark:>5}] {seat['seat']:<{width}} {seat['lane']}")
        # Only when there IS a detail: under `--no-detectors` nothing ran, so there is
        # nothing to say, and an indented blank line reads as a finding whose text is
        # missing rather than as a lane that was never checked.
        if not seat.get("clean") and seat.get("detail"):
            lines.append(f"          {seat['detail']}")
        for deferred in seat.get("defers", []):
            # PRINTED EVEN WHEN THE LANE IS CLEAN, which is the whole point: a clean mark
            # beside an unanswered half of the question is the reading this line prevents.
            lines.append(f"          NOT DECIDED HERE: {deferred}")

    if report.get("selected_by_scope"):
        # A short table should not read as a clean one. Naming the omission, and how
        # to undo it, is the difference between a filter and a silent narrowing.
        lines += [
            "",
            "  (lanes irrelevant to this change set were left out -- --all"
            " convenes the whole bench)",
        ]

    abstained = [s for s in report["lanes"] if s.get("abstained")]
    if abstained:
        lines += ["", "  ABSTAINED — seated, with nothing to judge yet:", ""]
        for seat in abstained:
            lines.append(f"  {seat['seat']:<{width}} {seat.get('abstained_why', '')}")
        lines.append("")

    awaiting = [s for s in report["lanes"] if s["kind"] != "detector" and not s.get("abstained")]
    if awaiting:
        lines += ["", "  ASKED OF YOU — no detector can decide these:", ""]
        for seat in awaiting:
            lines.append(f"  {seat['seat']:<{width}} {seat['question']}")
            lines.append(f"  {'':<{width}} shape: {seat['signature']}")
            # THE STANDARD IS WHAT MAKES A FINDING ARGUABLE ON SOMETHING OTHER THAN
            # SENIORITY. A seat asking a good question against nothing external is one
            # person's taste; naming the published standard gives the author a document
            # to read rather than an opinion to satisfy.
            if seat.get("standards"):
                lines.append(f"  {'':<{width}} standards: {', '.join(seat['standards'])}")
            for deferred in seat.get("defers", []):
                lines.append(f"  {'':<{width}} NOT DECIDED HERE: {deferred}")
            if seat["kind"] == "graded":
                lines.append(f"  {'':<{width}} fixture: {seat['fixture']}")
            else:
                lines.append(f"  {'':<{width}} unautomatable: {seat['why']}")
            if seat.get("reviewer"):
                lines.append(f"  {'':<{width}} convene: {seat['reviewer']}")
            lines.append("")

    if report["status"] == "unchecked":
        lines.append(
            "round-table: UNCHECKED - the detector lanes were not run, so this listing"
            f" answers nothing. {len(report['awaiting_judgment'])} lane(s) always need"
            " judgment — convene the reviewer named beside each."
        )
    elif report["status"] == "pass":
        lines.append(
            f"round-table: {report['detectors_run']} detector lane(s) clean;"
            f" {len(report['awaiting_judgment'])} lane(s) need judgment — convene the"
            " reviewer named beside each."
        )
    else:
        unrun = [s["lane"] for s in report["lanes"] if s.get("unrunnable")]
        found = [lane for lane in report["detectors_unclean"] if lane not in unrun]
        parts = []
        if found:
            parts.append(f"{len(found)} detector lane(s) found something — {', '.join(found)}")
        if unrun:
            # Said separately, and still not a pass: a review whose detectors could not run
            # is not a clean review, which is why `status` stays non-pass here.
            parts.append(
                f"{len(unrun)} lane(s) COULD NOT BE CHECKED — {', '.join(unrun)}."
                " Not findings; the detector packages are not installed here"
            )
        lines.append("round-table: " + ". ".join(parts) + ".")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Convene the review round table over the current change set."
    )
    parser.add_argument(
        "--json", action="store_true", help="Emit the report as JSON instead of a table."
    )
    parser.add_argument(
        "--no-detectors",
        action="store_true",
        help="List the lanes without running the detectors (fast, and answers nothing).",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help=(
            "Convene against THIS project instead of the one the convener lives in. Its"
            " own canonical/review_lanes.yml is read, so a project is asked its own"
            " questions, and each detector is told which tree to scan."
        ),
    )
    parser.add_argument(
        "--all",
        dest="all_seats",
        action="store_true",
        help=(
            "Convene every seat regardless of relevance to the change set."
            " Asking for the whole bench directly must always be possible --"
            " relevance is an inference about a diff, and an operator who wants"
            " all of them is not making one."
        ),
    )
    parser.add_argument(
        "--seat",
        default=None,
        help="Convene one seat alone (exact name). An unknown seat fails, naming the set.",
    )
    parser.add_argument(
        "--lane",
        dest="lane_id",
        default=None,
        help="Convene one lane alone (exact id). An unknown lane fails, naming the set.",
    )
    args = parser.parse_args(argv)

    try:
        report = convene(
            run_detectors=not args.no_detectors,
            repo_root=Path(args.repo_root) if args.repo_root else None,
            seat=args.seat,
            lane_id=args.lane_id,
            all_seats=args.all_seats,
        )
    except (KeyError, FileNotFoundError, ValueError) as exc:
        # NAMED, NOT SWALLOWED. A typo that convened nothing would print an empty table and
        # exit 0 -- a clean review of everything, which is the substitution every lane here
        # exists to refuse. ValueError added alongside the other two: a present-but-invalid
        # `.ds-review-lanes.yml` marker (core.work_orders.project_review_lanes) raises the
        # same way an empty registry already did, and deserves the same clean CLI message
        # rather than an uncaught traceback.
        print(f"round-table: {exc}".replace('"', ""), file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else _render(report))
    # "unchecked" is a deliberate listing, not a failure -- but it is not a pass
    # either, and the report says so.
    return 1 if report["status"] == "fail" else 0


if __name__ == "__main__":
    raise SystemExit(main())
