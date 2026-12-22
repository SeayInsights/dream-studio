"""The owner's side of a recorded run: approve a gate exception, promote the recorded result, read a workspace marker.

Everything here acts on what a finished run left behind (its evidence record, its clone, its marker) and on nothing the
provider can say. Three commands use it (``ds verified-run approve|promote|marker``, work order e35ea1de).

* ``approve`` answers one request, once: the owner's waiver of one waivable gate of one recorded run, bound to that run
  and the tree it checked. Asking again returns the approval already issued. A gate that is failing, or is not
  waivable, is refused and the refusal names why.
* ``promote`` is the only door through which a recorded result moves the target branch after the run has ended. It
  decides again from the record, not from the verdict the run printed: the gates that can be recomputed from the record
  are recomputed, so a cap stop or a rewrite that came after the verdict still counts. An owner exception is its own
  entry in the record, and the promotion entry cites it.
* ``marker`` says whether a directory is a Studio-managed run workspace. A directory that claims to be managed
  (the branch name, or a marker file) but whose marker cannot be read is reported as ``unreadable``, never as
  ``not_managed``.

THE LIMIT, stated. ``refuse_inside_provider`` stops a provider process that inherited the environment Studio gave it
from calling these commands. It is not a boundary against code running as the owner, which can clear an environment
variable; the same limit as ``approvals`` and ``check_runner`` state, and it is listed as open in
``docs/verified-runs/verification-status.md``.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from core.verified_runs.approvals import OwnerApproval, OwnerApprovals
from core.verified_runs.evidence import EvidenceStore, EvidenceTampered, RunRecord, read_record
from core.verified_runs.isolation import Capture, PromotionRefused, RunWorkspace, promote
from core.verified_runs.marker import MarkerReading, read_marker
from core.verified_runs.providers.base import PROVIDER_ENV
from core.verified_runs.verdict import (
    PASS,
    PASS_BY_EXCEPTION,
    Gate,
    Verdict,
    decide,
    exception_subject,
    gate_checks,
    gate_claims,
    gate_evidence,
    gate_ignored,
    gate_provider,
    gate_tree,
)


class OwnerActionRefused(Exception):
    """An owner action did not happen; the message says why and nothing was changed."""


# ---- who may call --------------------------------------------------------------------------------------------------


def refuse_inside_provider(environ: Mapping[str, str] | None = None) -> None:
    """Refuse when this process carries the marker Studio puts in every provider process's environment."""
    if (os.environ if environ is None else environ).get(PROVIDER_ENV):
        raise OwnerActionRefused(
            "this process was started by a provider run (its environment carries "
            f"{PROVIDER_ENV}); approving or promoting is the owner's act and a run cannot do it for itself"
        )


# ---- approvals kept by the owner -----------------------------------------------------------------------------------


def _approvals_file(home: Path, run_id: str) -> Path:
    return Path(home) / "approvals" / f"{run_id}.json"


def load_exceptions(home: Path, run_id: str) -> dict[str, OwnerApproval]:
    file = _approvals_file(home, run_id)
    if not file.is_file():
        return {}
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OwnerActionRefused(f"{file} cannot be read ({exc}); fix or remove it") from exc
    out: dict[str, OwnerApproval] = {}
    for gate, item in (raw.get("gate_exception") or {}).items():
        out[gate] = OwnerApproval(
            item["subject_hash"], item["issued_at"], item["mac"], item.get("approver", "owner")
        )
    return out


def _save_exceptions(home: Path, run_id: str, items: dict[str, OwnerApproval]) -> None:
    file = _approvals_file(home, run_id)
    file.parent.mkdir(parents=True, exist_ok=True)
    body = {
        "gate_exception": {
            gate: {
                "subject_hash": a.subject_hash,
                "issued_at": a.issued_at,
                "mac": a.mac,
                "approver": a.approver,
            }
            for gate, a in sorted(items.items())
        }
    }
    file.write_text(json.dumps(body, indent=2, sort_keys=True), encoding="utf-8")


# ---- deciding again from the record --------------------------------------------------------------------------------


def record_path(home: Path, run_id: str) -> Path:
    return Path(home) / "records" / run_id / "evidence.jsonl"


def _load(home: Path, run_id: str, anchor: str | None) -> RunRecord:
    path = record_path(home, run_id)
    if not path.is_file():
        raise OwnerActionRefused(f"no record for run {run_id!r} under {home}")
    record = read_record(path, expected_head=anchor)
    if record.status == "tampered":
        raise EvidenceTampered(record.chain.statement())
    if record.status != "complete":
        raise OwnerActionRefused(
            f"the record is {record.status} (missing: {', '.join(record.missing) or 'nothing'}); "
            "an incomplete run has no verdict to act on"
        )
    return record


def _last_review(record: RunRecord, section: str) -> dict[str, Any] | None:
    found = [p for p in record.payloads("note") if p.get("review") == section]
    return found[-1] if found else None


def _already_promoted(record: RunRecord) -> dict[str, Any] | None:
    done = [p for p in record.payloads("promotion") if p.get("result") == "promoted"]
    return done[-1] if done else None


_SEVERITY = {"pass": 0, "unverified": 1, "fail": 2}


def _worse(was: Gate, now: Gate) -> Gate:
    """The gate as recorded at verdict time, or as the record reads now, whichever is less favourable.

    The recomputed gate can only add what the record learned since (a cap stop, a rewrite). It never lifts a gate the
    run itself held back: a gate the session judged from more than the record (no named check) stays held.
    """
    return now if _SEVERITY[now.state] > _SEVERITY[was.state] else was


def decide_from_record(
    record: RunRecord,
    run_id: str,
    exceptions: dict[str, OwnerApproval],
    owner: OwnerApprovals,
) -> tuple[Verdict, int, str | None]:
    """The verdict as it stands now: record-derived gates recomputed, the rest taken from what the run recorded.

    Returns the verdict, the attempt it is for, and a reason the result must not be promoted even when it passes
    (an over-budget stop recorded for that attempt), or None.
    """
    recorded = _last_review(record, "verdict")
    if recorded is None:
        raise OwnerActionRefused(
            "the record holds no verdict: the run did not finish evaluating a result"
        )
    tree = recorded["tree_hash"]
    attempt = int(recorded["attempt"])
    fresh = {
        g.name: g
        for g in (
            gate_provider(record),
            gate_tree(record, tree),
            gate_ignored(record),
            gate_checks(record),
            gate_claims(record),
            gate_evidence(record),
        )
    }
    gates: list[Gate] = []
    for item in recorded["gates"]:
        was = Gate(item["name"], item["state"], item["detail"], bool(item["waivable"]))
        now = fresh.pop(item["name"], None)
        gates.append(was if now is None else _worse(was, now))
    gates.extend(fresh.values())
    verdict = decide(gates, tree, run_id, exceptions, owner)
    over = next(
        (
            p["over_budget"]
            for p in record.payloads("note")
            if p.get("attempt") == attempt and p.get("over_budget")
        ),
        None,
    )
    return verdict, attempt, over


# ---- approve -------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ApprovalAnswer:
    gate: str
    created: bool  # False: this gate had been approved already and nothing was issued
    approval: OwnerApproval


def pending_exceptions(home: Path, run_id: str, anchor: str | None = None) -> list[Gate]:
    """The gates of this run that an owner may waive, for the owner to choose from."""
    record = _load(home, run_id, anchor)
    owner = OwnerApprovals(home)
    verdict, _, _ = decide_from_record(record, run_id, load_exceptions(home, run_id), owner)
    return [
        g
        for g in verdict.gates
        if g.state == "unverified" and g.waivable and g.name not in verdict.waived
    ]


def approve_exception(
    home: Path, run_id: str, gate: str, *, confirmed: bool, anchor: str | None = None
) -> ApprovalAnswer:
    refuse_inside_provider()
    if not confirmed:
        raise OwnerActionRefused("an approval needs the owner's explicit yes; none was given")
    record = _load(home, run_id, anchor)
    owner = OwnerApprovals(home)
    existing = load_exceptions(home, run_id)
    verdict, _, _ = decide_from_record(record, run_id, {}, owner)
    named = {g.name: g for g in verdict.gates}
    if gate not in named:
        raise OwnerActionRefused(
            f"run {run_id} has no gate {gate!r}; its gates are: {', '.join(sorted(named))}"
        )
    if gate in existing:
        return ApprovalAnswer(gate, False, existing[gate])
    target = named[gate]
    if target.state != "unverified" or not target.waivable:
        why = (
            "it failed"
            if target.state == "fail"
            else "it passed" if target.state == "pass" else "it cannot be waived"
        )
        raise OwnerActionRefused(f"gate {gate!r} is {target.state} and {why}: nothing to waive")
    approval = owner.approve(exception_subject(run_id, gate, verdict.tree_hash))
    existing[gate] = approval
    _save_exceptions(home, run_id, existing)
    return ApprovalAnswer(gate, True, approval)


# ---- promote -------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class PromotionAnswer:
    outcome: str
    commit: str
    tree_hash: str
    waived: tuple[str, ...]
    head: str


def _workspace_from_marker(
    home: Path, run_id: str, record: RunRecord
) -> tuple[RunWorkspace, Capture]:
    path = Path(home) / "runs" / run_id
    if not path.is_dir():
        raise OwnerActionRefused(f"the run workspace {path} is gone; it cannot be promoted from")
    reading = read_marker(path)
    if reading.status != "managed" or reading.marker is None:
        raise OwnerActionRefused(
            f"the run workspace is {reading.status}: {reading.detail}; it cannot be promoted from"
        )
    body = reading.marker
    capture = record.capture() or {}
    if capture.get("base_commit") != body["base_commit"]:
        raise OwnerActionRefused(
            "the marker's base commit is not the one the record was captured against; "
            "the marker or the record is not for this run"
        )
    workspace = RunWorkspace(
        run_id,
        path,
        Path(body["target_repo"]),
        body["target_branch"],
        body["base_commit"],
        body["run_branch"],
    )
    cap = Capture(
        capture["commit"],
        capture["tree_hash"],
        tuple(f["path"] for f in capture.get("changed_files", [])),
        tuple(capture.get("ignored_paths", [])),
        bool(capture.get("ignored_truncated", False)),
    )
    return workspace, cap


def promote_recorded(
    home: Path, run_id: str, *, confirmed: bool, anchor: str | None = None
) -> PromotionAnswer:
    refuse_inside_provider()
    if not confirmed:
        raise OwnerActionRefused("a promotion needs the owner's explicit yes; none was given")
    record = _load(home, run_id, anchor)
    earlier = _already_promoted(record)
    if earlier is not None:
        raise OwnerActionRefused(
            f"run {run_id} was already promoted to {earlier.get('commit')}; nothing to do"
        )
    owner = OwnerApprovals(home)
    verdict, attempt, over = decide_from_record(
        record, run_id, load_exceptions(home, run_id), owner
    )
    store = EvidenceStore(record.path)
    if verdict.outcome not in (PASS, PASS_BY_EXCEPTION):
        store.append(
            "promotion",
            {"result": "refused", "outcome": verdict.outcome, "reason": verdict.summary()},
        )
        reasons = [
            f"{g.name}: {g.state}: {g.detail}"
            for g in verdict.gates
            if g.state != "pass" and g.name not in verdict.waived
        ]
        raise OwnerActionRefused(
            f"verdict {verdict.outcome}; nothing is promoted. Outstanding: " + "; ".join(reasons)
        )
    if over:
        store.append("promotion", {"result": "refused", "outcome": verdict.outcome, "reason": over})
        raise OwnerActionRefused(
            f"the run is over its budget ({over}); it is not promoted automatically"
        )
    workspace, cap = _workspace_from_marker(home, run_id, record)
    for name in verdict.waived:
        approval = load_exceptions(home, run_id)[name]
        store.append(
            "exception",
            {
                "gate": name,
                "attempt": attempt,
                "tree_hash": verdict.tree_hash,
                "subject_hash": approval.subject_hash,
                "issued_at": approval.issued_at,
                "approver": approval.approver,
            },
        )
    try:
        commit = promote(workspace, cap, verdict.promotion_request())
    except PromotionRefused as exc:
        store.append(
            "promotion", {"result": "refused", "outcome": verdict.outcome, "reason": str(exc)}
        )
        raise OwnerActionRefused(str(exc)) from exc
    entry = store.append(
        "promotion",
        {
            "result": "promoted",
            "outcome": verdict.outcome,
            "commit": commit,
            "tree_hash": verdict.tree_hash,
            "cites_exceptions": list(verdict.waived),
        },
    )
    return PromotionAnswer(
        verdict.outcome, commit, verdict.tree_hash, tuple(verdict.waived), entry["hash"]
    )


__all__ = [
    "MarkerReading",
    "OwnerActionRefused",
    "approve_exception",
    "pending_exceptions",
    "promote_recorded",
    "read_marker",
    "refuse_inside_provider",
]
