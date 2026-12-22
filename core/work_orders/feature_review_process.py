"""Authority-backed feature brief and bounded review policy.

The work-order description opts new feature work into this protocol. Existing work
orders keep their original admission rules. Briefs and decisions use versioned
``report`` artifacts in studio.db, never the non-authoritative files.db.
"""

from __future__ import annotations

import getpass
import json
import logging
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from core.work_orders.artifacts import (
    get_wo_artifact_envelope,
    list_artifacts_by_kind,
    list_wo_artifacts,
    set_wo_artifact,
)
from core.work_orders.type_registry import CODE, DATA, builtin_work_order_types

POLICY_MARKER = "[review-process: feature-v1]"
FEATURE_TYPES = frozenset(
    declared.name
    for declared in builtin_work_order_types()
    if declared.artifact_class in {CODE, DATA}
)
BRIEF_PREFIX = "feature-brief-v1:"
ROUND_PREFIX = "review-round-v1:"
OUTCOME_PREFIX = "feature-outcome-v1:"
REAL_RUN_PREFIX = "feature-real-run-v1:"
RELEASE_PREFIX = "feature-release-v1:"
FAILURE_DIMENSIONS = frozenset(
    {"data", "time", "versions", "environment", "dependencies", "actors"}
)
SEVERITIES = frozenset({"Blocker", "Major", "Minor", "Question"})
_LOG = logging.getLogger(__name__)
SECURITY_PATH_PARTS = ("/auth/", "/security/", "/sandbox/", "/iam/", "/tokens/", "/credentials/")
SECURITY_PATH_NAMES = (
    ".github/workflows/",
    ".github/actions/",
    ".gitlab-ci.yml",
    ".circleci/",
    "azure-pipelines",
    "Jenkinsfile",
)
SECURITY_FILE_HINTS = (
    "token",
    "credential",
    "secret",
    "oidc",
    "iam",
    "authz",
    "policy",
    "permission",
    "role",
)


def _new_version() -> str:
    """Keep authority records distinct even when two writes share a clock tick."""
    return f"{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}-{uuid.uuid4().hex[:12]}"


def policy_applies(description: str | None) -> bool:
    return POLICY_MARKER in (description or "")


def compose_policy(description: str, work_order_type: str | None, priority: str) -> str:
    """Mark new planned feature work at the authoring door; leave existing rows alone."""
    if work_order_type not in FEATURE_TYPES or priority == "defect":
        return description
    if policy_applies(description):
        return description
    return f"{description.rstrip()}\n\n{POLICY_MARKER}"


def _filled(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and value.strip() not in {"?", "TODO", "TBD", "____"}
    )


def _fields(value: Any, names: tuple[str, ...], prefix: str, errors: list[str]) -> None:
    if not isinstance(value, dict):
        errors.append(f"{prefix} must be an object")
        return
    for name in names:
        if not _filled(value.get(name)):
            errors.append(f"{prefix}.{name} is required")


def validate_feature_brief(brief: Any) -> list[str]:
    """Refuse an incomplete pre-code contract without judging its prose quality."""
    errors: list[str] = []
    if not isinstance(brief, dict):
        return ["feature brief must be a JSON object"]
    _fields(
        brief,
        (
            "feature",
            "owner",
            "spec",
            "outcome",
            "threat_note",
            "privacy_impact",
            "untrusted_content",
        ),
        "brief",
        errors,
    )
    if not isinstance(brief.get("security_boundary"), bool):
        errors.append("brief.security_boundary must be true or false")
    _fields(
        brief.get("success"),
        ("metric", "source", "target", "real_run_check"),
        "success",
        errors,
    )
    _fields(brief.get("scope"), ("in", "out", "next_step"), "scope", errors)
    _fields(
        brief.get("riskiest_assumption"),
        ("claim", "real_check", "checked_at", "result"),
        "riskiest_assumption",
        errors,
    )
    _fields(
        brief.get("change_impact"),
        ("callers", "old_clients", "upgrade", "rollback", "left_behind"),
        "change_impact",
        errors,
    )
    due = (
        (brief.get("success") or {}).get("readback_due")
        if isinstance(brief.get("success"), dict)
        else None
    )
    try:
        date.fromisoformat(due)
    except (TypeError, ValueError):
        errors.append("success.readback_due must be an ISO date")

    future = brief.get("future_fit")
    if not isinstance(future, list) or not future:
        errors.append("future_fit needs at least one F, N, or S component")
    else:
        for index, item in enumerate(future):
            _fields(item, ("component",), f"future_fit[{index}]", errors)
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("horizon"), str)
                or item.get("horizon") not in {"F", "N", "S"}
            ):
                errors.append(f"future_fit[{index}].horizon must be F, N, or S")
                continue
            if item["horizon"] == "N":
                _fields(
                    item,
                    ("dependency", "replacement_cost", "revisit_trigger"),
                    f"future_fit[{index}]",
                    errors,
                )
            if item["horizon"] == "S":
                _fields(item, ("reason",), f"future_fit[{index}]", errors)

    failures = brief.get("failure_modes")
    if not isinstance(failures, list):
        errors.append("failure_modes must be a list")
    else:
        seen: set[str] = set()
        for index, item in enumerate(failures):
            _fields(item, ("case", "expected"), f"failure_modes[{index}]", errors)
            if not isinstance(item, dict):
                continue
            dimension = item.get("dimension")
            if not isinstance(dimension, str) or dimension not in FAILURE_DIMENSIONS:
                errors.append(f"failure_modes[{index}].dimension must name a required dimension")
            else:
                seen.add(dimension)
            if not (_filled(item.get("test")) or _filled(item.get("no_test_reason"))):
                errors.append(f"failure_modes[{index}] needs a test or no_test_reason")
        for missing in sorted(FAILURE_DIMENSIONS - seen):
            errors.append(f"failure_modes is missing {missing}")

    capabilities = brief.get("new_capabilities")
    if not isinstance(capabilities, list):
        errors.append("new_capabilities must be a list (empty when none)")
    else:
        for index, item in enumerate(capabilities):
            _fields(
                item,
                ("capability", "other_actors", "reach", "scale", "chain", "guard", "monitor"),
                f"new_capabilities[{index}]",
                errors,
            )
    workarounds = brief.get("workarounds")
    if not isinstance(workarounds, list):
        errors.append("workarounds must be a list (empty when none)")
    else:
        for index, item in enumerate(workarounds):
            _fields(
                item,
                ("condition", "version", "regression_test", "exit_ticket", "path_alignment"),
                f"workarounds[{index}]",
                errors,
            )
    words = brief.get("words_to_keep_true")
    if not isinstance(words, list) or not words or not all(_filled(word) for word in words):
        errors.append("words_to_keep_true must list at least one checked statement")
    return errors


def _latest(
    work_order_id: str, prefix: str, *, db_path: Path | None = None
) -> dict[str, Any] | None:
    rows = [
        (key, content)
        for key, content in list_wo_artifacts(work_order_id, "report", db_path=db_path)
        if key.startswith(prefix)
    ]
    if not rows:
        return None
    return json.loads(max(rows)[1])


def latest_brief(work_order_id: str, *, db_path: Path | None = None) -> dict[str, Any] | None:
    return _latest(work_order_id, BRIEF_PREFIX, db_path=db_path)


def save_brief(work_order_id: str, brief: Any, *, db_path: Path | None = None) -> dict[str, Any]:
    errors = validate_feature_brief(brief)
    if errors:
        return {"ok": False, "errors": errors}
    from core.work_orders.review_answers import read_dispatch, work_order_project

    if work_order_project(work_order_id, db_path=db_path) is None:
        return {"ok": False, "errors": [f"no work order {work_order_id}"]}
    if read_dispatch(work_order_id, db_path=db_path) is not None:
        return {
            "ok": False,
            "errors": [
                "the brief is locked after review dispatch; redesign needs a new work order"
            ],
        }
    stamp = _new_version()
    stored = set_wo_artifact(
        work_order_id,
        "report",
        json.dumps(brief, sort_keys=True),
        instance_key=f"{BRIEF_PREFIX}{stamp}",
        db_path=db_path,
        generator="ds work-order process brief",
    )
    return {
        "ok": bool(stored),
        "version": stamp,
        "errors": [] if stored else ["authority did not store the brief"],
    }


def brief_refusal(
    work_order_id: str, description: str | None, *, db_path: Path | None = None
) -> str | None:
    if not policy_applies(description):
        return None
    brief = latest_brief(work_order_id, db_path=db_path)
    if brief is None:
        return f"feature brief required before starting: ds work-order process brief {work_order_id} --file <brief.json>"
    errors = validate_feature_brief(brief)
    return "; ".join(errors) if errors else None


def security_boundary(paths: list[str]) -> bool:
    """Conservative path signal; a reviewer may also declare a boundary manually."""
    for raw in paths:
        path = str(raw).replace("\\", "/")
        low = f"/{path.lower().lstrip('/')}"
        if any(part in low for part in SECURITY_PATH_PARTS):
            return True
        if any(name.lower() in path.lower() for name in SECURITY_PATH_NAMES):
            return True
        if any(hint in Path(path).name.lower() for hint in SECURITY_FILE_HINTS):
            return True
    return False


def readback_due(
    brief: dict[str, Any], *, today: date | None = None, released_at: date | None = None
) -> dict[str, Any]:
    due = (
        released_at + timedelta(days=30)
        if released_at
        else date.fromisoformat(brief["success"]["readback_due"])
    )
    now = today or datetime.now(UTC).date()
    return {"due": due.isoformat(), "days_remaining": (due - now).days, "overdue": now > due}


def _work_order_description(work_order_id: str, *, db_path: Path | None = None) -> str | None:
    from core.config.database import connect_existing
    from core.work_orders.artifacts import _resolve_db

    conn = connect_existing(_resolve_db(db_path))
    try:
        row = conn.execute(
            "SELECT description FROM business_work_orders WHERE work_order_id=?",
            (work_order_id,),
        ).fetchone()
        return str(row[0] or "") if row else None
    finally:
        conn.close()


def _round_record(
    work_order_id: str, round_no: int, *, db_path: Path | None = None
) -> dict[str, Any] | None:
    prefix = f"{ROUND_PREFIX}{round_no}:"
    records = [
        (key, content)
        for key, content in list_wo_artifacts(work_order_id, "report", db_path=db_path)
        if key.startswith(prefix)
    ]
    if not records:
        return None
    parsed = json.loads(max(records)[1])
    if not isinstance(parsed, dict):
        raise ValueError("round decision artifact is not an object")
    return parsed


def _round_findings(
    work_order_id: str, round_no: int, *, db_path: Path | None = None
) -> set[tuple[str, str]]:
    from core.work_orders.review_answers import _all_reviewer_docs

    found: set[tuple[str, str]] = set()
    for doc in _all_reviewer_docs(work_order_id, db_path=db_path):
        reviewer = str(doc.get("reviewer") or "")
        for submission in doc.get("submissions") or []:
            if submission.get("round") != round_no:
                continue
            for answer in submission.get("lanes") or []:
                if answer.get("verdict") == "finding":
                    found.add((reviewer, str(answer.get("lane") or "")))
    return found


def _significant_lanes(record: dict[str, Any] | None) -> set[str]:
    return {
        str(item["lane"])
        for item in (record or {}).get("findings") or []
        if item.get("severity") in {"Blocker", "Major"} and item.get("disposition") == "kept"
    }


def round_permission(
    work_order_id: str, prior_round: int, *, db_path: Path | None = None
) -> tuple[bool, str, set[str]]:
    """Decide whether another round may begin and which old lanes it may carry."""
    description = _work_order_description(work_order_id, db_path=db_path)
    if description is None:
        return False, "work order is absent from authority", set()
    if not policy_applies(description):
        return True, "legacy work order", set()
    if prior_round == 0:
        return True, "first round", set()
    prior = _round_record(work_order_id, prior_round, db_path=db_path)
    if prior is None:
        return False, f"round {prior_round} needs a chair decision before another dispatch", set()
    significant = _significant_lanes(prior)
    if not significant:
        return (
            False,
            f"round {prior_round} found no new Blocker or Major; review has converged",
            set(),
        )
    if prior_round == 1:
        return True, "review fixes and significant lanes only", significant
    if prior_round == 2:
        earlier = _round_record(work_order_id, 1, db_path=db_path) or {}
        first_count = sum(
            item.get("severity") in {"Blocker", "Major"} and item.get("disposition") == "kept"
            for item in earlier.get("findings") or []
        )
        current_count = sum(
            item.get("severity") in {"Blocker", "Major"} and item.get("disposition") == "kept"
            for item in prior.get("findings") or []
        )
        if first_count and current_count * 2 > first_count:
            return (
                False,
                "round two exceeds half the first round's significant findings; revise the brief",
                set(),
            )
        new_blockers = {
            str(item["lane"])
            for item in prior.get("findings") or []
            if item.get("severity") == "Blocker"
            and item.get("disposition") == "kept"
            and str(item.get("lane")) not in _significant_lanes(earlier)
        }
        if not new_blockers or not prior.get("paused"):
            return (
                False,
                "a third round requires a new Blocker in round two and a recorded pause",
                set(),
            )
        return True, "exceptional third round", new_blockers
    return False, "the three-round hard cap has been reached", set()


def allowed_followup_lanes(
    work_order_id: str,
    prior_sha: str,
    sha: str,
    change_root: Path,
    registry_root: Path | None = None,
    *,
    db_path: Path | None = None,
) -> set[str]:
    """Second and third rounds see the fix delta plus previously significant lanes."""
    from core.gates.round_table import _lanes, changed_paths, lane_is_relevant
    from core.work_orders.review_answers import read_dispatch

    prior = read_dispatch(work_order_id, db_path=db_path) or {}
    permitted, reason, carried = round_permission(
        work_order_id, int(prior.get("round", 0)), db_path=db_path
    )
    if not permitted:
        raise ValueError(reason)
    delta = changed_paths(change_root, commit=sha, base=prior_sha)
    if not delta:
        raise ValueError("a fix round needs a committed change after the prior dispatch")
    fresh = {
        str(lane["id"])
        for lane in _lanes(registry_root)
        if lane.get("scope") and lane_is_relevant(lane, delta)
    }
    return carried | fresh


def save_round_decision(
    work_order_id: str, decision: Any, *, db_path: Path | None = None
) -> dict[str, Any]:
    """Grade every recorded finding; do not let a chair omit an inconvenient one."""
    if not policy_applies(_work_order_description(work_order_id, db_path=db_path)):
        return {"ok": False, "errors": ["this work order does not use feature-review-v1"]}
    from core.work_orders.review_answers import read_dispatch, review_status

    dispatch = read_dispatch(work_order_id, db_path=db_path)
    if dispatch is None:
        return {"ok": False, "errors": ["dispatch a review round first"]}
    round_no = int(dispatch.get("round", 0))
    if not isinstance(decision, dict) or decision.get("round") != round_no:
        return {"ok": False, "errors": [f"decision must name current round {round_no}"]}
    if decision.get("sha") != dispatch.get("sha"):
        return {"ok": False, "errors": ["decision SHA does not match the dispatched image"]}
    if not _filled(decision.get("chair")):
        return {"ok": False, "errors": ["chair identity is required"]}
    status = review_status(work_order_id, db_path=db_path)
    if status["unanswered"]:
        return {
            "ok": False,
            "errors": ["all dispatched reviewer lanes must answer before chair grading"],
        }
    raw = decision.get("findings")
    if not isinstance(raw, list):
        return {"ok": False, "errors": ["findings must be a list, including when empty"]}
    expected = _round_findings(work_order_id, round_no, db_path=db_path)
    actual: set[tuple[str, str]] = set()
    errors: list[str] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            errors.append(f"findings[{index}] must be an object")
            continue
        key = (str(item.get("reviewer") or ""), str(item.get("lane") or ""))
        if key in actual:
            errors.append(f"duplicate grading for {key}")
        actual.add(key)
        if not isinstance(item.get("severity"), str) or item.get("severity") not in SEVERITIES:
            errors.append(f"{key} needs Blocker, Major, Minor, or Question")
        if not isinstance(item.get("disposition"), str) or item.get("disposition") not in {
            "kept",
            "duplicate",
        }:
            errors.append(f"{key} needs a kept or duplicate disposition")
        if item.get("disposition") == "duplicate" and not _filled(item.get("duplicate_of")):
            errors.append(f"{key} needs duplicate_of")
    if actual != expected:
        errors.append(
            f"chair grades must cover exactly the round's findings; missing={sorted(expected - actual)}, extra={sorted(actual - expected)}"
        )
    valid_items = [item for item in raw if isinstance(item, dict)]
    kept = {
        f"{item.get('reviewer')}:{item.get('lane')}"
        for item in valid_items
        if item.get("disposition") == "kept"
    }
    for item in valid_items:
        if item.get("disposition") == "duplicate" and item.get("duplicate_of") not in kept:
            errors.append(
                "duplicate_of must name another kept finding as reviewer:lane in this round"
            )
    if round_no > 1:
        previous = _round_record(work_order_id, round_no - 1, db_path=db_path)
        if previous is None:
            errors.append("previous round has no chair decision")
        else:
            prior_minor = {
                (item.get("reviewer"), item.get("lane"))
                for item in previous.get("findings") or []
                if item.get("severity") == "Minor"
            }
            for item in valid_items:
                if (item.get("reviewer"), item.get("lane")) in prior_minor and item.get(
                    "severity"
                ) in {"Major", "Blocker"}:
                    errors.append("a repeated Minor cannot be promoted by repetition")
    if any(item.get("severity") == "Minor" for item in valid_items) and not _filled(
        decision.get("minor_note")
    ):
        errors.append("Minors need one batch note and cannot start another round")
    if "paused" in decision and not isinstance(decision["paused"], bool):
        errors.append("paused must be true or false")
    if decision.get("paused") and not _filled(decision.get("pause_reason")):
        errors.append("a paused review needs a pause_reason")
    if errors:
        return {"ok": False, "errors": errors}
    record = dict(decision)
    record["recorded_at"] = datetime.now(UTC).isoformat()
    record["recorded_by"] = getpass.getuser()
    record["brief_version"] = _latest_key(work_order_id, BRIEF_PREFIX, db_path=db_path)
    stored = set_wo_artifact(
        work_order_id,
        "report",
        json.dumps(record, sort_keys=True),
        instance_key=f"{ROUND_PREFIX}{round_no}:{_new_version()}",
        db_path=db_path,
        generator="ds work-order process round",
    )
    return {
        "ok": bool(stored),
        "round": round_no,
        "significant": len(_significant_lanes(record)),
        "errors": [] if stored else ["authority did not store the round"],
    }


def blocking_findings(
    work_order_id: str, findings: list[dict[str, Any]], *, db_path: Path | None = None
) -> list[dict[str, Any]]:
    """A classified Minor or Question is recorded once and does not hold the next round."""
    if not policy_applies(_work_order_description(work_order_id, db_path=db_path)):
        return findings
    blocked: list[dict[str, Any]] = []
    for finding in findings:
        decision = _round_record(work_order_id, int(finding.get("round", 0)), db_path=db_path)
        grade = next(
            (
                item
                for item in (decision or {}).get("findings") or []
                if item.get("lane") == finding.get("lane")
                and item.get("reviewer") == finding.get("reviewer")
            ),
            None,
        )
        if grade is None or (
            grade.get("disposition") == "kept" and grade.get("severity") in {"Blocker", "Major"}
        ):
            blocked.append(finding)
    return blocked


def recorded_independent_ai_review(
    work_order_id: str, sha: str, *, db_path: Path | None = None
) -> bool:
    """Check the recorded review's shape and commit, without attesting its producer.

    The envelope's generator is caller supplied. This check is useful for reporting,
    but does not establish that a separate grader actually produced the verdict.
    """
    raw, envelope = get_wo_artifact_envelope(work_order_id, "review_verdict", db_path=db_path)
    if not raw or not envelope:
        return False
    if envelope.get("generator") != "ds work-order verify":
        return False
    if envelope.get("head_commit_sha") != sha:
        return False
    try:
        verdict = json.loads(raw)
    except (TypeError, ValueError) as exc:
        _LOG.warning("independent AI review verdict is malformed: %s", exc)
        verdict = None
    if not isinstance(verdict, dict):
        return False
    table = verdict.get("round_table")
    commits = verdict.get("graded_commits")
    return bool(
        verdict.get("work_order_id") == work_order_id
        and verdict.get("passed") is True
        and verdict.get("grader_mode") == "provider"
        and not verdict.get("unreviewable")
        and isinstance(table, dict)
        and table.get("seats")
        and isinstance(commits, list)
        and any(
            isinstance(commit, str) and len(commit) >= 7 and sha.startswith(commit)
            for commit in commits
        )
    )


def verified_independent_ai_review(
    work_order_id: str, sha: str, *, db_path: Path | None = None
) -> bool:
    """Fail closed until the review producer is isolated from authority writes.

    The current verifier and a coding agent can run as the same local user. Either can
    call the generic artifact writer, so a matching generator string and commit are
    not an admission credential. No protected producer receipt exists yet.
    """
    return False


def _latest_key(work_order_id: str, prefix: str, *, db_path: Path | None = None) -> str | None:
    keys = [
        key
        for key, _ in list_wo_artifacts(work_order_id, "report", db_path=db_path)
        if key.startswith(prefix)
    ]
    return max(keys) if keys else None


def save_outcome(
    work_order_id: str, outcome: Any, *, db_path: Path | None = None
) -> dict[str, Any]:
    brief = latest_brief(work_order_id, db_path=db_path)
    if brief is None:
        return {"ok": False, "errors": ["feature brief is missing"]}
    release = _latest(work_order_id, RELEASE_PREFIX, db_path=db_path)
    if release is None:
        return {"ok": False, "errors": ["record the actual release before the 30-day readback"]}
    errors: list[str] = []
    _fields(outcome, ("observed_at", "actual", "source"), "outcome", errors)
    if isinstance(outcome, dict):
        if outcome.get("source") != brief["success"]["source"]:
            errors.append("outcome.source must be the source named in the brief")
        bugs = outcome.get("followup_bugs")
        if not isinstance(bugs, int) or isinstance(bugs, bool) or bugs < 0:
            errors.append("outcome.followup_bugs must be a nonnegative count")
        try:
            observed = date.fromisoformat(outcome.get("observed_at"))
            due = date.fromisoformat(release["released_at"]) + timedelta(days=30)
            if observed < due:
                errors.append("the 30-day outcome cannot be certified before its readback date")
            if observed > datetime.now(UTC).date():
                errors.append("outcome.observed_at cannot be in the future")
        except (TypeError, ValueError):
            errors.append("outcome.observed_at must be an ISO date")
    if errors:
        return {"ok": False, "errors": errors}
    stamp = _new_version()
    stored = set_wo_artifact(
        work_order_id,
        "report",
        json.dumps(outcome, sort_keys=True),
        instance_key=f"{OUTCOME_PREFIX}{stamp}",
        db_path=db_path,
        generator="ds work-order process outcome",
    )
    return {"ok": bool(stored), "errors": [] if stored else ["authority did not store the outcome"]}


def process_status(work_order_id: str, *, db_path: Path | None = None) -> dict[str, Any]:
    description = _work_order_description(work_order_id, db_path=db_path)
    if description is None:
        return {"ok": False, "errors": [f"no work order {work_order_id}"]}
    brief = latest_brief(work_order_id, db_path=db_path)
    from core.work_orders.review_answers import read_dispatch

    dispatch = read_dispatch(work_order_id, db_path=db_path)
    rounds = [
        _round_record(work_order_id, number, db_path=db_path)
        for number in range(1, int((dispatch or {}).get("round", 0)) + 1)
    ]
    release = _latest(work_order_id, RELEASE_PREFIX, db_path=db_path)
    released_at = date.fromisoformat(release["released_at"]) if release else None
    due = readback_due(brief, released_at=released_at) if brief else None
    counts: dict[str, int] = {severity: 0 for severity in sorted(SEVERITIES)}
    by_lane: dict[str, int] = {}
    by_reviewer: dict[str, int] = {}
    for round_record in rounds:
        for finding in (round_record or {}).get("findings") or []:
            if finding.get("disposition") != "kept":
                continue
            severity = str(finding.get("severity") or "")
            lane = str(finding.get("lane") or "")
            reviewer = str(finding.get("reviewer") or "")
            if severity in counts:
                counts[severity] += 1
            by_lane[lane] = by_lane.get(lane, 0) + 1
            by_reviewer[reviewer] = by_reviewer.get(reviewer, 0) + 1
    outcome = _latest(work_order_id, OUTCOME_PREFIX, db_path=db_path)
    changed = (dispatch or {}).get("change_set")
    security_change = security_boundary(changed if isinstance(changed, list) else []) or bool(
        brief and brief.get("security_boundary")
    )
    return {
        "ok": True,
        "work_order_id": work_order_id,
        "policy_applies": policy_applies(description),
        "brief_complete": bool(brief and not validate_feature_brief(brief)),
        "brief_version": _latest_key(work_order_id, BRIEF_PREFIX, db_path=db_path),
        "review_rounds": rounds,
        "finding_stats": {
            "by_severity": counts,
            "by_lane": by_lane,
            "by_reviewer": by_reviewer,
            "post_merge_bugs": outcome.get("followup_bugs") if outcome else None,
        },
        "readback": due,
        "release": release,
        "outcome_recorded": outcome is not None,
        "outcome": outcome,
        "real_run_recorded": bool(
            dispatch and recorded_real_run(work_order_id, str(dispatch.get("sha")), db_path=db_path)
        ),
        "real_run_verified": bool(
            dispatch and verified_real_run(work_order_id, str(dispatch.get("sha")), db_path=db_path)
        ),
        "independent_ai_review_recorded": bool(
            dispatch
            and recorded_independent_ai_review(
                work_order_id, str(dispatch.get("sha")), db_path=db_path
            )
        ),
        "independent_ai_review_verified": bool(
            dispatch
            and verified_independent_ai_review(
                work_order_id, str(dispatch.get("sha")), db_path=db_path
            )
        ),
        "evidence_producer_boundary": "unavailable: reviewer and real-run records share generic authority writes",
        "security_boundary": security_change,
    }


def save_real_run(
    work_order_id: str, request: Any, *, db_path: Path | None = None
) -> dict[str, Any]:
    """Run the brief's real check in the dispatched image and store its actual result."""
    from core.work_orders.review_answers import read_dispatch, run_review_command

    brief = latest_brief(work_order_id, db_path=db_path)
    dispatch = read_dispatch(work_order_id, db_path=db_path)
    if brief is None or dispatch is None:
        return {"ok": False, "errors": ["feature brief and review dispatch are required"]}
    if (
        not isinstance(request, dict)
        or request.get("command") != brief["success"]["real_run_check"]
    ):
        return {"ok": False, "errors": ["command must match success.real_run_check in the brief"]}
    try:
        run = run_review_command(work_order_id, str(request["command"]), db_path=db_path)
    except (RuntimeError, ValueError) as exc:
        return {"ok": False, "errors": [str(exc)]}
    evidence = {
        "command": request["command"],
        "sha": dispatch["sha"],
        "image": dispatch["image"],
        "exit_code": run.get("exit_code"),
        "output_sha256": run.get("output_sha256"),
        "output_tail": str(run.get("output_tail") or "")[-1000:],
        "observed_at": datetime.now(UTC).isoformat(),
    }
    stamp = _new_version()
    stored = set_wo_artifact(
        work_order_id,
        "report",
        json.dumps(evidence, sort_keys=True),
        instance_key=f"{REAL_RUN_PREFIX}{stamp}",
        db_path=db_path,
        generator="ds work-order process real-run",
    )
    passed = evidence["exit_code"] == 0
    return {
        "ok": bool(stored) and passed,
        "evidence": evidence if stored else None,
        "errors": (
            []
            if stored and passed
            else ["real-run check failed"] if stored else ["authority did not store the real run"]
        ),
    }


def recorded_real_run(work_order_id: str, sha: str, *, db_path: Path | None = None) -> bool:
    """Check the recorded command result's shape, without attesting its producer."""
    from core.work_orders.review_answers import read_dispatch

    evidence = _latest(work_order_id, REAL_RUN_PREFIX, db_path=db_path)
    brief = latest_brief(work_order_id, db_path=db_path)
    dispatch = read_dispatch(work_order_id, db_path=db_path)
    return bool(
        evidence
        and brief
        and dispatch
        and evidence.get("sha") == sha == dispatch.get("sha")
        and evidence.get("image") == dispatch.get("image")
        and isinstance(brief.get("success"), dict)
        and evidence.get("command") == brief["success"].get("real_run_check")
        and isinstance(evidence.get("output_sha256"), str)
        and evidence["output_sha256"]
        and evidence.get("exit_code") == 0
    )


def verified_real_run(work_order_id: str, sha: str, *, db_path: Path | None = None) -> bool:
    """Fail closed until a protected runner attests the Docker command result."""
    return False


def save_release(
    work_order_id: str, release: Any, *, db_path: Path | None = None
) -> dict[str, Any]:
    if latest_brief(work_order_id, db_path=db_path) is None:
        return {"ok": False, "errors": ["feature brief is missing"]}
    errors: list[str] = []
    _fields(release, ("released_at", "evidence"), "release", errors)
    if isinstance(release, dict):
        try:
            released_at = date.fromisoformat(release.get("released_at"))
            if released_at > datetime.now(UTC).date():
                errors.append("release.released_at cannot be in the future")
        except (TypeError, ValueError):
            errors.append("release.released_at must be an ISO date")
    if errors:
        return {"ok": False, "errors": errors}
    stamp = _new_version()
    stored = set_wo_artifact(
        work_order_id,
        "report",
        json.dumps(release, sort_keys=True),
        instance_key=f"{RELEASE_PREFIX}{stamp}",
        db_path=db_path,
        generator="ds work-order process release",
    )
    return {"ok": bool(stored), "errors": [] if stored else ["authority did not store the release"]}


def due_outcomes(*, today: date | None = None, db_path: Path | None = None) -> list[dict[str, Any]]:
    """List feature readbacks that have reached their planned date without an outcome."""
    latest: dict[str, tuple[str, dict[str, Any]]] = {}
    for work_order_id, key, content, _updated_at in list_artifacts_by_kind(
        "report", db_path=db_path
    ):
        if not key.startswith(BRIEF_PREFIX):
            continue
        try:
            brief = json.loads(content)
        except ValueError:
            continue
        if work_order_id not in latest or key > latest[work_order_id][0]:
            latest[work_order_id] = (key, brief)
    due: list[dict[str, Any]] = []
    for work_order_id, (_key, brief) in latest.items():
        if validate_feature_brief(brief):
            continue
        release = _latest(work_order_id, RELEASE_PREFIX, db_path=db_path)
        if release is None:
            continue
        readback = readback_due(
            brief, today=today, released_at=date.fromisoformat(release["released_at"])
        )
        if readback["days_remaining"] > 0:
            continue
        if _latest(work_order_id, OUTCOME_PREFIX, db_path=db_path) is not None:
            continue
        due.append(
            {
                "work_order_id": work_order_id,
                **readback,
                "metric": brief["success"]["metric"],
                "source": brief["success"]["source"],
            }
        )
    return sorted(due, key=lambda item: (item["due"], item["work_order_id"]))
