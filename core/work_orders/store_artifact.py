"""Store a work order's ``security_scan`` / ``api_contract`` artifact through the ds CLI.

THE GAP (work order 798de0f1). An authentication work order closes through three gates that
read artifacts: ``api_contract_and_security_review`` and ``security_scan`` (both need a stored
artifact) and ``change_impact_affirmed`` (which has a command). Nothing in the CLI stored an
``api_contract`` or a ``security_scan``, and the gates refuse the other ways in: a file
backfilled from ``.planning`` carries no provenance envelope, which the ``security_scan``
gate rejects on any work order created after the cutover, and a contract on such a work
order must also read ``Status: Ratified``. The only writer left was ``set_wo_artifact`` from
Python with an invented generator name -- forging provenance -- or ``--force``.

THE TWO ARTIFACTS ARE NOT THE SAME KIND OF CLAIM, so they are not stored the same way.

``security_scan`` is a MEASUREMENT. The content is never taken from the caller: this module
RUNS the repository's own diff-scoped scanner (``core.gates.security_scan``) in the work
order's project and records what it found, so the text could only have come from a run. A
finding is written as a ``BLOCKED:`` line and blocks the close, as it should.

``api_contract`` is a DECISION. It is the operator's text, and ratification is the
operator's act: a contract that already says ``Status: Ratified`` is refused (it cannot
ratify itself), and ``ratify=True`` is the only way to produce one -- the CLI asks for it at
a terminal. This is a tripwire against an agent that skips the instruction, not a security
boundary: a program running as the same user can supply a terminal.

Both are stored inside a provenance envelope naming the real command as the generator and
the real head commit of the work order's repository.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SECURITY_GENERATOR = "ds work-order store-artifact security_scan"
CONTRACT_GENERATOR = "ds work-order store-artifact api_contract"
RATIFIED_GENERATOR = CONTRACT_GENERATOR + " --ratify"

#: Shorter than this is not a contract.
_MIN_CONTRACT_CHARS = 40

KINDS = ("security_scan", "api_contract")


def render_security_scan(result: dict[str, Any], *, base: str, root: Path) -> str:
    """The artifact text for one scanner run. ``BLOCKED:`` appears only on a finding."""
    findings = result.get("offenders") or []
    files = result.get("files_checked") or []
    lines = [
        "# Security scan",
        "",
        "Scanner: core.gates.security_scan (parsed anti-pattern scan of changed files)",
        f"Repository: {root}",
        f"Scope: files changed against {base} plus uncommitted and untracked files",
        f"Files checked: {len(files)}",
        f"Verdict: {'FAIL' if findings else 'PASS'}",
        "",
        "Limit: this is a diff-scoped static scan for known anti-patterns. It is not a"
        " dependency audit, a penetration test or a review of the design.",
        "",
    ]
    if findings:
        lines.append("## Findings")
        lines += [
            f"BLOCKED: {f.get('file')}:{f.get('line')} {f.get('label')} -- "
            f"{(f.get('message') or '').splitlines()[0] if f.get('message') else ''}"
            for f in findings
        ]
    else:
        lines.append("## Findings")
        lines.append("None.")
    if files:
        lines += ["", "## Files checked", *[f"- {name}" for name in files]]
    return "\n".join(lines) + "\n"


def store_security_scan(
    work_order_id: str,
    *,
    db_path: Path,
    project_root: Path | None,
    base_ref: str | None = None,
) -> dict[str, Any]:
    """Run the scanner in the work order's repository and store what it found."""
    from core.gates import security_scan
    from core.work_orders.artifacts import set_wo_artifact
    from core.work_orders.project_roots import git_kind

    if project_root is None:
        return {
            "ok": False,
            "error": "the work order's project resolves to no code root, so there is nothing"
            " to scan (and the Dream Studio repository is never scanned in its place)",
        }
    if git_kind(project_root) is None:
        return {
            "ok": False,
            "error": f"{project_root} is not a git repository, so the changed files cannot be"
            " determined and a scan of it would read as clean without having looked",
        }
    base = base_ref or os.environ.get("DREAM_STUDIO_BASE_REF") or "origin/main"
    result = security_scan.run(base_ref=base_ref, repo_root=project_root)
    text = render_security_scan(result, base=base, root=project_root)
    stored = set_wo_artifact(
        work_order_id,
        "security_scan",
        text,
        db_path=db_path,
        generator=SECURITY_GENERATOR,
        project_root=project_root,
    )
    return _report(
        work_order_id,
        "security_scan",
        stored,
        db_path,
        SECURITY_GENERATOR,
        verdict="FAIL" if result.get("offenders") else "PASS",
        files_checked=len(result.get("files_checked") or []),
        findings=len(result.get("offenders") or []),
    )


def ratified_text(text: str, *, by: str, when: str) -> str:
    """``text`` with its lifecycle Status set to Ratified and the ratifier recorded."""
    from core.gates.spec_ratification import _STATUS_RE

    match = _STATUS_RE.search(text)
    if match:
        body = text[: match.start(1)] + "Ratified" + text[match.end(1) :]
    else:
        body = "Status: Ratified\n\n" + text
    return body.rstrip("\n") + f"\n\nRatified-By: {by} at {when}\n"


def store_api_contract(
    work_order_id: str,
    *,
    content: str,
    db_path: Path,
    project_root: Path | None,
    ratify: bool = False,
    ratified_by: str | None = None,
) -> dict[str, Any]:
    """Store an operator-authored contract; only ``ratify=True`` can make it Ratified."""
    from core.gates.spec_ratification import RATIFIED, parse_spec_status
    from core.work_orders.artifacts import set_wo_artifact

    if len(content.strip()) < _MIN_CONTRACT_CHARS:
        return {
            "ok": False,
            "error": f"the contract is under {_MIN_CONTRACT_CHARS} characters; that is not a"
            " contract",
        }
    claimed = parse_spec_status(content)
    if claimed == RATIFIED and not ratify:
        return {
            "ok": False,
            "error": "the contract already says 'Status: Ratified'. A contract cannot ratify"
            " itself: change its Status to Draft and ratify it with --ratify, which asks the"
            " owner at a terminal",
        }
    generator = CONTRACT_GENERATOR
    stored_text = content
    if ratify:
        if not ratified_by or not ratified_by.strip():
            return {"ok": False, "error": "ratification must name who ratified it"}
        stored_text = ratified_text(
            content, by=ratified_by.strip(), when=datetime.now(UTC).isoformat(timespec="seconds")
        )
        generator = RATIFIED_GENERATOR
    stored = set_wo_artifact(
        work_order_id,
        "api_contract",
        stored_text,
        db_path=db_path,
        generator=generator,
        project_root=project_root,
    )
    return _report(
        work_order_id,
        "api_contract",
        stored,
        db_path,
        generator,
        status=parse_spec_status(stored_text) or "missing",
    )


def _report(
    work_order_id: str,
    kind: str,
    stored: bool,
    db_path: Path,
    generator: str,
    **extra: Any,
) -> dict[str, Any]:
    """What was stored, read BACK from the authority rather than echoed from the input."""
    from core.work_orders.artifacts import get_wo_artifact_envelope

    if not stored:
        return {
            "ok": False,
            "error": "artifact not stored (the artifact table is absent in this authority)",
        }
    _content, envelope = get_wo_artifact_envelope(work_order_id, kind, db_path=db_path)
    envelope = envelope or {}
    return {
        "ok": True,
        "work_order_id": work_order_id,
        "kind": kind,
        "generator": envelope.get("generator", generator),
        "head_commit_sha": envelope.get("head_commit_sha"),
        "created_at": envelope.get("created_at"),
        **extra,
    }
