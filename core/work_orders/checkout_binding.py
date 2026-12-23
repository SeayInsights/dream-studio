"""Governed correction of a work order's recorded Git checkout."""

from __future__ import annotations

import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .delivery_boundary import (
    _GIT_TIMEOUT,
    _boundary_transaction,
    _git_ancestor,
    _git_head,
    _write_bound_boundary,
    read_checkout_marker,
    read_delivery_boundary,
)
from .project_roots import resolve_project_roots, validate_checkout


def _commit_exists(checkout: Path, sha: str) -> bool:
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


def bind_delivery_checkout(
    work_order_id: str,
    *,
    checkout: Path,
    base_commit: str,
    end_commit: str | None,
    reason: str,
    db_path: Path,
) -> dict[str, Any]:
    """Correct a boundary with explicit commits and preserve its prior values."""
    from .artifacts import get_wo_artifact
    from .range_attribution import read_owned_commits

    if len(reason.strip()) < 20:
        raise ValueError("checkout correction requires a reason of at least 20 characters")
    if not re.fullmatch(r"[0-9a-fA-F]{40,64}", base_commit):
        raise ValueError("base commit must be a full commit SHA")
    if end_commit is not None and not re.fullmatch(r"[0-9a-fA-F]{40,64}", end_commit):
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
        if row is None or row[0] not in {"created", "in_progress", "blocked"}:
            raise ValueError("checkout can be corrected only before review or publication")
        boundary = read_delivery_boundary(work_order_id, db_path=db_path, conn=conn)
        marker = read_checkout_marker(work_order_id, db_path=db_path)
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
                Path(boundary.get("repo_root") or "").resolve() == selected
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
        if get_wo_artifact(work_order_id, "review_verdict", db_path=db_path):
            raise ValueError(
                "existing review verdict must be resolved before changing the checkout"
            )
        if read_owned_commits(work_order_id, db_path=db_path):
            raise ValueError(
                "recorded commit ownership must be triaged before changing the checkout"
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
