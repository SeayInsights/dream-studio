"""Governed correction of a work order's recorded Git checkout."""

from __future__ import annotations

import re
import hashlib
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .delivery_boundary import (
    _GIT_TIMEOUT,
    _boundary_transaction,
    _bound_root_is_valid,
    _bound_root_matches,
    _git_ancestor,
    _git_head,
    _write_bound_boundary,
    read_checkout_marker,
    read_delivery_boundary,
)
from .project_roots import resolve_project_roots, validate_checkout


def _full_commit_sha(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{40,64}", value) is not None


def _commit_exists(checkout: Path, sha: str) -> bool:
    if not _full_commit_sha(sha):
        return False
    try:
        result = subprocess.run(
            ["git", "cat-file", "-e", f"{sha}^{{commit}}"],
            cwd=checkout,
            capture_output=True,
            timeout=_GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"cannot inspect commit {sha}: {exc}") from exc
    return result.returncode == 0


def _commit_descends_from(checkout: Path, base: str, end: str) -> bool:
    if not _full_commit_sha(base) or not _full_commit_sha(end):
        return False
    try:
        result = subprocess.run(
            ["git", "merge-base", "--is-ancestor", base, end],
            cwd=checkout,
            capture_output=True,
            timeout=_GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("cannot inspect recorded end lineage") from exc
    if result.returncode not in (0, 1):
        raise ValueError("cannot inspect recorded end lineage")
    return result.returncode == 0


def bind_delivery_checkout(
    work_order_id: str,
    *,
    checkout: Path,
    base_commit: str,
    end_commit: str | None,
    reason: str,
    db_path: Path,
    supersede_review: bool = False,
) -> dict[str, Any]:
    """Correct a boundary with explicit commits and preserve its prior values."""
    from .artifacts import get_wo_artifact, set_wo_artifact
    from .range_attribution import (
        OWNERSHIP_KEY,
        OWNERSHIP_KIND,
        _first_parent_commits_in,
        _ownership_index,
    )

    if len(reason.strip()) < 20:
        raise ValueError("checkout correction requires a reason of at least 20 characters")
    if not _full_commit_sha(base_commit):
        raise ValueError("base commit must be a full commit SHA")
    if end_commit is not None and not _full_commit_sha(end_commit):
        raise ValueError("end commit must be a full commit SHA")
    declared = resolve_project_roots(work_order_id, db_path).declared
    if declared is None:
        raise ValueError("work order has no registered project path")
    selected = validate_checkout(declared, checkout)
    head, why = _git_head(selected)
    if head is None:
        raise ValueError(f"checkout has no readable HEAD: {why}")
    if end_commit is not None and end_commit.lower() != head.lower():
        raise ValueError("end commit must equal the selected checkout's current HEAD")
    if end_commit is not None and end_commit.lower() == base_commit.lower():
        raise ValueError("a completed work order cannot bind an empty commit range")
    for sha in (base_commit, end_commit):
        if sha is not None and not _commit_exists(selected, sha):
            raise ValueError(f"commit {sha} is not present in the selected checkout")
    if not _git_ancestor(base_commit, head, selected):
        raise ValueError("base commit is not an ancestor of the selected checkout HEAD")

    with _boundary_transaction(db_path) as conn:
        row = conn.execute(
            "SELECT status FROM business_work_orders WHERE work_order_id = ?", (work_order_id,)
        ).fetchone()
        if row is None or row[0] not in {"created", "in_progress", "blocked", "ci_issues"}:
            raise ValueError("checkout can be corrected only before review or publication")
        boundary = read_delivery_boundary(work_order_id, db_path=db_path, conn=conn)
        marker = read_checkout_marker(work_order_id, db_path=db_path)
        if (
            boundary
            and boundary.get("checkout_bound")
            and not _bound_root_is_valid(boundary.get("repo_root"))
        ):
            raise ValueError("recorded checkout root is missing or invalid")
        ci_repair = row[0] == "ci_issues"
        if supersede_review and (
            ci_repair
            or not boundary
            or not boundary.get("checkout_bound")
            or not _bound_root_matches(boundary.get("repo_root"), selected)
            or not boundary.get("end_commit")
            or end_commit is None
            or boundary.get("end_commit") == end_commit.lower()
        ):
            raise ValueError(
                "review supersession requires a changed end in the same unpublished checkout"
            )
        # An older CLI could stamp the registered checkout's HEAD while this work
        # order was bound to a linked checkout. Such an end is impossible under its
        # own recorded base. Permit a reviewed correction of that invalid end only;
        # a valid but divergent end still cannot be rewritten as a CI repair.
        invalid_prior_end = bool(
            ci_repair
            and boundary
            and boundary.get("end_commit")
            and isinstance(boundary.get("start_commit"), str)
            and _commit_exists(selected, boundary["start_commit"])
            and _commit_exists(selected, boundary["end_commit"])
            and not _commit_descends_from(
                selected, boundary["start_commit"], boundary["end_commit"]
            )
        )
        if ci_repair and (
            not boundary
            or not boundary.get("checkout_bound")
            or not _bound_root_matches(boundary.get("repo_root"), selected)
            or boundary.get("start_commit") != base_commit.lower()
            or not boundary.get("end_commit")
            or end_commit is None
            or not (
                _git_ancestor(boundary["end_commit"], end_commit, selected) or invalid_prior_end
            )
        ):
            raise ValueError("CI repair must extend the recorded end in the same checkout and base")
        try:
            bound_row = conn.execute(
                "SELECT checkout_bound FROM business_work_orders WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()
        except Exception as exc:  # schema 161 remains valid until migration 162 ships
            if "no such column: checkout_bound" not in str(exc).lower():
                raise
            bound_row = None
        if bound_row and bound_row[0] and boundary is None:
            raise ValueError(
                "prior checkout binding evidence is missing; correction requires recovery"
            )
        if boundary and boundary.get("checkout_bound"):
            same = (
                _bound_root_matches(boundary.get("repo_root"), selected)
                and boundary.get("start_commit") == base_commit.lower()
                and boundary.get("end_commit") == (end_commit.lower() if end_commit else None)
            )
            if same:
                if marker is None:
                    _write_bound_boundary(
                        work_order_id,
                        boundary,
                        conn=conn,
                        db_path=db_path,
                        generator="ds work-order bind-checkout (marker repair)",
                        project_root=selected,
                    )
                elif (
                    marker.get("repo_root") != str(selected)
                    or marker.get("start_commit") != base_commit.lower()
                ):
                    raise ValueError("checkout marker disagrees with the recorded boundary")
                return {
                    "ok": True,
                    "work_order_id": work_order_id,
                    "repo_root": str(selected),
                    "start_commit": base_commit.lower(),
                    "end_commit": end_commit.lower() if end_commit else None,
                    "marker_repaired": marker is None,
                }
        prior_verdict = get_wo_artifact(work_order_id, "review_verdict", db_path=db_path)
        verdict_archive: str | None = None
        passing_supersession = False
        if prior_verdict:
            try:
                parsed_verdict = json.loads(prior_verdict)
            except (TypeError, ValueError) as exc:
                raise ValueError("existing review verdict is unreadable") from exc
            passing_supersession = (
                supersede_review
                and isinstance(parsed_verdict, dict)
                and parsed_verdict.get("passed") is True
            )
            if (
                not isinstance(parsed_verdict, dict)
                or (
                    parsed_verdict.get("passed") is not False
                    and not (ci_repair and parsed_verdict.get("passed") is True)
                    and not passing_supersession
                )
                or (supersede_review and not passing_supersession)
            ):
                raise ValueError(
                    "existing passing or uncertain review verdict must be resolved before changing the checkout"
                )
            verdict_archive = (
                "superseded_review_verdict_"
                + hashlib.sha256(prior_verdict.encode("utf-8", errors="surrogatepass")).hexdigest()[
                    :16
                ]
            )
        if ci_repair and not prior_verdict:
            raise ValueError("CI repair requires a prior review verdict")
        if supersede_review and not prior_verdict:
            raise ValueError("review supersession requires a prior passing verdict")
        prior_owned_raw = get_wo_artifact(
            work_order_id, OWNERSHIP_KIND, instance_key=OWNERSHIP_KEY, db_path=db_path
        )
        owned_archive: str | None = None
        new_owned: list[str] = []
        if prior_owned_raw:
            try:
                prior_owned = json.loads(prior_owned_raw)
            except (TypeError, ValueError) as exc:
                raise ValueError("recorded commit ownership is unreadable") from exc
            commits = prior_owned.get("commits") if isinstance(prior_owned, dict) else None
            if not isinstance(commits, list) or any(not isinstance(c, str) for c in commits):
                raise ValueError("recorded commit ownership is unreadable")
            if commits:
                if verdict_archive is None and prior_verdict is not None:
                    raise ValueError(
                        "recorded commit ownership needs a failed review before changing the checkout"
                    )
                other_owners = _ownership_index(db_path, work_order_id, strict=True)
                new_owned = [
                    sha
                    for sha in reversed(
                        _first_parent_commits_in(f"{base_commit}..{head}", selected)
                    )
                    if sha not in other_owners
                ]
                if not new_owned:
                    raise ValueError("the corrected checkout has no commits to own")
                owned_archive = (
                    "superseded_owned_commits_"
                    + hashlib.sha256(
                        prior_owned_raw.encode("utf-8", errors="surrogatepass")
                    ).hexdigest()[:16]
                )
        if marker is not None and (
            not boundary
            or not boundary.get("checkout_bound")
            or marker.get("repo_root") != boundary.get("repo_root")
            or marker.get("start_commit") != boundary.get("start_commit")
        ):
            raise ValueError("checkout marker disagrees with the prior boundary")
        previous = {
            "repo_root": boundary.get("repo_root") if boundary else None,
            "start_commit": boundary.get("start_commit") if boundary else None,
            "end_commit": boundary.get("end_commit") if boundary else None,
            "ended_at": boundary.get("ended_at") if boundary else None,
            "corrected_at": datetime.now(UTC).isoformat(),
            "reason": reason.strip(),
        }
        if verdict_archive:
            previous[
                (
                    "superseded_review_archive"
                    if ci_repair or passing_supersession
                    else "failed_review_archive"
                )
            ] = verdict_archive
        if owned_archive:
            previous["owned_commits_archive"] = owned_archive
        boundary = boundary or {
            "work_order_id": work_order_id,
            "started_at": datetime.now(UTC).isoformat(),
        }
        history = boundary.get("checkout_binding_history") or []
        if not isinstance(history, list):
            raise ValueError("existing checkout correction history is unreadable")
        boundary.update(
            repo_root=str(selected),
            start_commit=base_commit.lower(),
            checkout_bound=True,
            checkout_binding_history=[*history, previous],
        )
        if end_commit:
            boundary["end_commit"] = end_commit.lower()
        else:
            boundary.pop("end_commit", None)
            boundary.pop("ended_at", None)
        boundary.pop("start_commit_reason", None)
        boundary.pop("end_commit_reason", None)
        if verdict_archive:
            archived = set_wo_artifact(
                work_order_id,
                "report",
                prior_verdict,
                instance_key=verdict_archive,
                db_path=db_path,
                generator="ds work-order bind-checkout (superseded review)",
                project_root=selected,
                conn=conn,
            )
            if not archived:
                raise ValueError("review verdict could not be archived")
            if ci_repair or passing_supersession:
                invalidated = set_wo_artifact(
                    work_order_id,
                    "review_verdict",
                    json.dumps(
                        {
                            "passed": False,
                            "reason": (
                                "superseded by CI repair"
                                if ci_repair
                                else "superseded by checkout correction; new range requires review"
                            ),
                        }
                    ),
                    db_path=db_path,
                    generator="ds work-order bind-checkout (review invalidated)",
                    project_root=selected,
                    conn=conn,
                )
                if not invalidated:
                    raise ValueError("review verdict could not be invalidated")
        if owned_archive:
            archived = set_wo_artifact(
                work_order_id,
                "report",
                prior_owned_raw,
                instance_key=owned_archive,
                db_path=db_path,
                generator="ds work-order bind-checkout (superseded commit ownership)",
                project_root=selected,
                conn=conn,
            )
            reassigned = set_wo_artifact(
                work_order_id,
                OWNERSHIP_KIND,
                json.dumps({"commits": new_owned}, indent=2),
                instance_key=OWNERSHIP_KEY,
                db_path=db_path,
                generator="ds work-order bind-checkout (reassigned commit ownership)",
                project_root=selected,
                conn=conn,
            )
            if not archived or not reassigned:
                raise ValueError("commit ownership correction could not be recorded")
        _write_bound_boundary(
            work_order_id,
            boundary,
            conn=conn,
            db_path=db_path,
            generator="ds work-order bind-checkout",
            project_root=selected,
        )
    return {
        "ok": True,
        "work_order_id": work_order_id,
        "repo_root": str(selected),
        "start_commit": base_commit.lower(),
        "end_commit": end_commit.lower() if end_commit else None,
    }
