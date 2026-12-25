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

import functools
import json
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping

from core.verified_runs.approvals import OwnerApproval, OwnerApprovals
from core.verified_runs.evidence import (
    EvidenceStore,
    EvidenceTampered,
    RunRecord,
    capture_files,
    read_record,
    record_promotion,
)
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
    gate_check_isolation,
    gate_claims,
    gate_evidence,
    gate_ignored,
    gate_provider,
    gate_tree,
)


class OwnerActionRefused(Exception):
    """An owner action did not happen; the message says why and nothing was changed."""

    #: True once the refusal is in the run's ``owner-actions.jsonl`` (with the outcome it was refused for).
    logged: bool = False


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
    """The approvals stored for a run. A file that is not what ``approve`` writes is refused, never half-read."""
    file = _approvals_file(home, run_id)
    if not file.is_file():
        return {}
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OwnerActionRefused(f"{file} cannot be read ({exc}); fix or remove it") from exc
    items = raw.get("gate_exception") if isinstance(raw, dict) else None
    if not isinstance(items, dict):
        raise OwnerActionRefused(f"{file} is not an approvals file; fix or remove it")
    out: dict[str, OwnerApproval] = {}
    for gate, item in items.items():
        fields = ("subject_hash", "issued_at", "mac")
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in fields):
            raise OwnerActionRefused(
                f"{file}: the entry for gate {gate!r} is malformed; remove it and approve again"
            )
        out[gate] = OwnerApproval(
            item["subject_hash"], item["issued_at"], item["mac"], str(item.get("approver", "owner"))
        )
    return out


def _save_exceptions(home: Path, run_id: str, items: dict[str, OwnerApproval]) -> None:
    """Write the whole file to a sibling and swap it in, so a reader never sees half of it."""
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
    staging = file.with_name(f"{file.name}.{os.getpid()}.tmp")
    staging.write_text(json.dumps(body, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(staging, file)


_LOCK_STALE_S = 60.0


@contextmanager
def _approvals_lock(home: Path, run_id: str, wait_s: float = 15.0) -> Iterator[None]:
    """One owner command at a time per run: two approvals cannot overwrite each other, two promotes cannot overlap."""
    lock = _approvals_file(home, run_id).with_suffix(".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + wait_s
    while True:
        try:
            handle = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except (FileExistsError, PermissionError) as exc:
            # PermissionError: on Windows a lock being deleted by the process that held it refuses a new open.
            # With no lock there and a folder this process may not write to, it is not a lock at all.
            if (
                isinstance(exc, PermissionError)
                and not lock.exists()
                and not os.access(lock.parent, os.W_OK)
            ):
                raise OwnerActionRefused(
                    f"cannot create {lock}: this account may not write to {lock.parent}"
                ) from None
            try:
                age = time.time() - lock.stat().st_mtime
            except FileNotFoundError:
                age = 0.0  # released between the open and the stat: try again
            if age > _LOCK_STALE_S:
                lock.unlink(missing_ok=True)  # left by a process that died
                continue
            if time.monotonic() > deadline:
                raise OwnerActionRefused(
                    f"another owner command for run {run_id} holds {lock}; remove it if none is running"
                ) from None
            time.sleep(0.05)
    try:
        yield
    finally:
        os.close(handle)
        lock.unlink(missing_ok=True)


def _is_folder_name(run_id: str) -> bool:
    """True for a name that is one folder under the records folder: not empty, not ``.`` or ``..``, no separator."""
    return bool(run_id) and run_id not in (".", "..") and run_id == Path(run_id).name


def _logged(action: str):
    """Keep every refusal of an owner action that names a recorded run, whatever refused it.

    A run id that is not a folder name, or has no record folder, has nothing to attach a log to and is not given one:
    a mistyped id must not create folders.
    """

    def wrap(func):
        @functools.wraps(func)
        def inner(home: Path, run_id: str, *args: Any, **kwargs: Any):
            try:
                return func(home, run_id, *args, **kwargs)
            except (OwnerActionRefused, EvidenceTampered) as exc:
                if (
                    not getattr(exc, "logged", False)
                    and _is_folder_name(run_id)
                    and record_path(home, run_id).parent.is_dir()
                ):
                    _log_refusal(home, run_id, action, "", str(exc))
                raise

        return inner

    return wrap


def _log_refusal(home: Path, run_id: str, action: str, outcome: str, reason: str) -> None:
    """Keep a refused owner action. It is NOT written to the hash chain: a refusal changes no evidence, and adding it
    there would move the head the owner anchored, making every later anchored command report the record rewritten.
    """
    path = record_path(home, run_id).with_name("owner-actions.jsonl")
    entry = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "action": action,
        "result": "refused",
        "outcome": outcome,
        "reason": reason,
    }
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")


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
    (an over-budget stop recorded for that attempt), or None. A record whose entries are not shaped as Studio writes
    them (one rewritten with its hashes recomputed, which an unanchored read cannot tell from the original) is a
    refusal, not a traceback.
    """
    try:
        return _decide_from_record(record, run_id, exceptions, owner)
    except _UNSHAPED as exc:
        raise _unshaped(exc) from exc


_UNSHAPED = (KeyError, TypeError, AttributeError, ValueError, IndexError)


def _unshaped(exc: Exception) -> OwnerActionRefused:
    return OwnerActionRefused(
        f"the record is not shaped like one Studio writes ({type(exc).__name__}: {exc}); "
        "it cannot be acted on"
    )


def _decide_from_record(
    record: RunRecord,
    run_id: str,
    exceptions: dict[str, OwnerApproval],
    owner: OwnerApprovals,
) -> tuple[Verdict, int, str | None]:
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
            gate_check_isolation(record),
            gate_claims(record),
            gate_evidence(record),
        )
    }
    gates: list[Gate] = []
    for item in recorded["gates"]:
        was = Gate(item["name"], item["state"], item["detail"], bool(item["waivable"]))
        now = fresh.pop(item["name"], None)
        gates.append(was if now is None else _worse(was, now))
    # A record produced before this gate existed is never grandfathered into promotion.
    if "check_isolation" in fresh:
        gates.append(fresh["check_isolation"])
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


def waiver_blockers(verdict: Verdict, over: str | None) -> list[str]:
    """Why waiving any one gate would not let this run pass: a failed gate, a gate that cannot be waived, or a cap."""
    reasons = [
        f"{g.name}: {g.state}: {g.detail}"
        for g in verdict.gates
        if g.name not in verdict.waived
        and (g.state == "fail" or (g.state != "pass" and not g.waivable))
    ]
    if over:
        reasons.append(f"over budget: {over}")
    return reasons


def pending_exceptions(home: Path, run_id: str, anchor: str | None = None) -> list[Gate]:
    """The gates of this run that an owner may waive, for the owner to choose from. Empty when nothing the owner can
    waive would let the run pass (see ``why_nothing_to_waive``)."""
    record = _load(home, run_id, anchor)
    owner = OwnerApprovals(home)
    verdict, _, over = decide_from_record(record, run_id, load_exceptions(home, run_id), owner)
    if waiver_blockers(verdict, over):
        return []
    return [g for g in verdict.gates if g.state == "unverified" and g.name not in verdict.waived]


def why_nothing_to_waive(home: Path, run_id: str, anchor: str | None = None) -> list[str]:
    record = _load(home, run_id, anchor)
    verdict, _, over = decide_from_record(record, run_id, {}, OwnerApprovals(home))
    return waiver_blockers(verdict, over)


@_logged("approve")
def approve_exception(
    home: Path, run_id: str, gate: str, *, confirmed: bool, anchor: str | None = None
) -> ApprovalAnswer:
    refuse_inside_provider()
    if not confirmed:
        raise OwnerActionRefused("an approval needs the owner's explicit yes; none was given")
    record = _load(home, run_id, anchor)
    owner = OwnerApprovals(home)
    verdict, _, over = decide_from_record(record, run_id, {}, owner)
    named = {g.name: g for g in verdict.gates}
    if gate not in named:
        raise OwnerActionRefused(
            f"run {run_id} has no gate {gate!r}; its gates are: {', '.join(sorted(named))}"
        )
    target = named[gate]
    if target.state != "unverified" or not target.waivable:
        why = (
            "it failed"
            if target.state == "fail"
            else "it passed" if target.state == "pass" else "it cannot be waived"
        )
        raise OwnerActionRefused(f"gate {gate!r} is {target.state} and {why}: nothing to waive")
    blockers = waiver_blockers(verdict, over)
    if blockers:
        raise OwnerActionRefused(
            f"waiving {gate!r} would not let run {run_id} pass; outstanding: " + "; ".join(blockers)
        )
    subject = exception_subject(run_id, gate, verdict.tree_hash)
    with _approvals_lock(home, run_id):
        existing = load_exceptions(home, run_id)
        if gate in existing and owner.verify(existing[gate], subject):
            return ApprovalAnswer(gate, False, existing[gate])
        # none yet, or one that no longer verifies (another tree or key): issue a fresh one in its place
        approval = owner.approve(subject)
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
    asked = (record.payloads("request") or [{}])[0]
    if (
        capture.get("base_commit") != body["base_commit"]
        or asked.get("target_repo") != body["target_repo"]
        or asked.get("target_branch") != body["target_branch"]
    ):
        raise OwnerActionRefused(
            "the marker does not name the repository, branch and base commit the record was made for; "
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
        tuple(f["path"] for f in capture_files(capture)),
        tuple(capture.get("ignored_paths", [])),
        bool(capture.get("ignored_truncated", False)),
    )
    return workspace, cap


@_logged("promote")
def promote_recorded(
    home: Path, run_id: str, *, confirmed: bool, anchor: str | None = None
) -> PromotionAnswer:
    refuse_inside_provider()
    if not confirmed:
        raise OwnerActionRefused("a promotion needs the owner's explicit yes; none was given")
    _load(
        home, run_id, anchor
    )  # a run with no record is refused here, before a lock folder is made for it
    # One owner command per run at a time. Two promotes of the same run that overlapped each read "not yet promoted",
    # and the one that lost the race restored the checkout to the old tip: the target branch lost the commit the
    # other had just promoted, or both recorded a promotion.
    with _approvals_lock(home, run_id):
        return _promote_recorded_locked(home, run_id, anchor)


def _promote_recorded_locked(home: Path, run_id: str, anchor: str | None) -> PromotionAnswer:
    record = _load(
        home, run_id, anchor
    )  # read again under the lock: another promote may have finished
    earlier = _already_promoted(record)
    if earlier is not None:
        raise OwnerActionRefused(
            f"run {run_id} was already promoted to {earlier.get('commit')}; nothing to do"
        )
    exceptions = load_exceptions(home, run_id)
    verdict, attempt, over = decide_from_record(record, run_id, exceptions, OwnerApprovals(home))

    def refuse(outcome: str, reason: str, message: str) -> OwnerActionRefused:
        _log_refusal(home, run_id, "promote", outcome, reason)
        refused = OwnerActionRefused(message)
        refused.logged = True
        return refused

    if verdict.outcome not in (PASS, PASS_BY_EXCEPTION):
        reasons = [
            f"{g.name}: {g.state}: {g.detail}"
            for g in verdict.gates
            if g.state != "pass" and g.name not in verdict.waived
        ]
        raise refuse(
            verdict.outcome,
            verdict.summary(),
            f"verdict {verdict.outcome}; nothing is promoted. Outstanding: " + "; ".join(reasons),
        )
    if over:
        raise refuse(
            verdict.outcome,
            over,
            f"the run is over its budget ({over}); it is not promoted automatically",
        )
    try:
        workspace, cap = _workspace_from_marker(home, run_id, record)
    except _UNSHAPED as exc:
        raise _unshaped(exc) from exc
    try:
        commit = promote(workspace, cap, verdict.promotion_request())
    except PromotionRefused as exc:
        raise refuse(verdict.outcome, str(exc), str(exc)) from exc
    entry = record_promotion(
        EvidenceStore(record.path),
        outcome=verdict.outcome,
        tree_hash=verdict.tree_hash,
        commit=commit,
        attempt=attempt,
        waived={name: exceptions[name] for name in verdict.waived},
    )
    return PromotionAnswer(
        verdict.outcome, commit, verdict.tree_hash, tuple(verdict.waived), entry["hash"]
    )


__all__ = [
    "MarkerReading",
    "OwnerActionRefused",
    "approve_exception",
    "pending_exceptions",
    "waiver_blockers",
    "why_nothing_to_waive",
    "promote_recorded",
    "read_marker",
    "refuse_inside_provider",
]
