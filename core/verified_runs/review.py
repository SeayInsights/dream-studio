"""The reviewable view of one task: what was asked, what changed, what was checked, and what is still open.

The view is built from the evidence record alone, so a reviewer who holds the record (and, ideally, the head hash
recorded elsewhere) sees what the harness saw, not what the agent reported. The pieces the verdict was computed from
-- the verdict and its gates, the duplicate report, the contract report, the mutation results and the change set --
are not separate entry kinds; ``record_review_inputs`` writes each as a ``note`` entry so they are part of the same
tamper-evident chain and the view needs nothing else.

What the view cannot show is stated in it (``limits``): only mediated tool calls are observed, so a clean view is not
a statement that nothing else happened.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from typing import Any

from core.verified_runs.evidence import (
    CANNOT_DETECT_UNANCHORED,
    DETECTS,
    EvidenceStore,
    RunRecord,
    capture_files,
    evaluate_claims,
    verify_event_log,
    verify_log_artifacts,
)

SECTIONS = ("verdict", "duplicates", "contracts", "effectiveness", "changes")

LIMITS = (
    "Only tool calls the harness mediated are recorded; an action taken outside that path is unverified, not absent.",
    "The changed-file list is a comparison of the base and the final tree, not a capture of every tool action.",
    "A passing check shows the tests as written passed; it does not show the code is correct.",
    "Check isolation is reported per check; only isolated results count as Studio-managed verification. "
    "An isolated check runs in a disposable container (no network, read-only root, no host mounts), "
    "but the code is still the provider's, so read it before trusting a pass.",
    "A record that is not anchored to a head hash held elsewhere cannot show it was not rewritten as a whole "
    "or cut short at the end.",
)


def record_review_inputs(
    store: EvidenceStore,
    attempt: int,
    *,
    verdict: Any = None,
    duplicates: Any = None,
    contracts: Any = None,
    effectiveness: Any = None,
    changes: Any = None,
) -> None:
    """Write what the verdict was computed from into the record. Anything not supplied is not recorded."""
    if verdict is not None:
        _note(
            store,
            attempt,
            "verdict",
            {
                "outcome": verdict.outcome,
                "tree_hash": verdict.tree_hash,
                "gates": [
                    {"name": g.name, "state": g.state, "detail": g.detail, "waivable": g.waivable}
                    for g in verdict.gates
                ],
                "waived": list(verdict.waived),
                "rejected": list(verdict.rejected),
            },
        )
    if duplicates is not None:
        _note(
            store,
            attempt,
            "duplicates",
            {
                "status": duplicates.status,
                "indexed_commit": duplicates.indexed_commit,
                "detail": duplicates.detail,
                "overrides": list(duplicates.overrides),
                "rejected": list(duplicates.rejected),
                "flags": [
                    {
                        "function": flag.key,
                        "status": flag.status,
                        "detail": flag.detail,
                        "candidates": [
                            {
                                "key": c.key,
                                "kind": c.kind,
                                "strength": round(c.strength, 3),
                                "reason": c.reason,
                            }
                            for c in flag.candidates
                        ],
                    }
                    for flag in duplicates.flags
                ],
            },
        )
    if contracts is not None:
        _note(
            store,
            attempt,
            "contracts",
            {
                "checked": list(contracts.checked),
                "gaps": [
                    {"function": g.function, "item": g.item, "reason": g.reason}
                    for g in contracts.gaps
                ],
            },
        )
    if effectiveness is not None:
        _note(
            store,
            attempt,
            "effectiveness",
            {
                "results": [
                    {
                        "function": e.function,
                        "status": e.status,
                        "killed": e.killed,
                        "tried": e.tried,
                        "surviving": list(e.surviving),
                        "detail": e.detail,
                    }
                    for e in effectiveness
                ]
            },
        )
    if changes is not None:
        _note(
            store,
            attempt,
            "changes",
            {
                "added": sorted(changes.names(("added",))),
                "changed": sorted(changes.names(("changed",))),
                "renamed": sorted(changes.names(("renamed",))),
                "removed": sorted(f"{f.path}::{f.qualname}" for f in changes.removed),
                "unsupported": list(changes.unsupported),
                "unparsable": list(changes.unparsable),
            },
        )


def _note(store: EvidenceStore, attempt: int, section: str, body: dict[str, Any]) -> None:
    store.append("note", {"review": section, "attempt": attempt, **body})


@dataclass
class ReviewView:
    run_status: str  # complete | incomplete | tampered | unreadable (verifies, but not shaped as Studio writes it)
    chain: str
    head: str
    missing_kinds: tuple[str, ...]
    event_log: str | None  # None when the raw log is the one the record hashed
    request: str
    criteria: list[str]
    provider: dict[str, Any]
    tree_hash: str | None
    changed_files: list[dict[str, Any]]
    sections: dict[str, dict[str, Any] | None]
    checks: list[dict[str, Any]]
    claims: list[dict[str, Any]]
    approvals: list[dict[str, Any]]
    attempts: list[dict[str, Any]]
    stop: dict[str, Any] | None
    spend: dict[str, Any]
    limits: tuple[str, ...] = field(default=LIMITS)

    @property
    def unresolved_claims(self) -> list[dict[str, Any]]:
        return [c for c in self.claims if c["status"] != "verified"]

    def as_dict(self) -> dict[str, Any]:
        out = {k: v for k, v in self.__dict__.items()}
        out["unresolved_claims"] = self.unresolved_claims
        return out

    def to_json(self) -> str:
        return json.dumps(self.as_dict(), indent=2, sort_keys=True, default=list)

    def render(self) -> str:
        lines: list[str] = []
        add = lines.append
        verdict = self.sections.get("verdict")
        add(f"RUN {self.run_status.upper()}  tree {self.tree_hash or 'none captured'}")
        if self.run_status == "tampered":
            add(
                "THE RECORD DOES NOT VERIFY. Nothing below is evidence, and its contents are not interpreted "
                "here: read the file itself to see what it now says."
            )
        add(f"record: {self.chain}  (head {self.head or 'none'})")
        if self.missing_kinds:
            add(f"record is missing: {', '.join(self.missing_kinds)}")
        if self.event_log:
            add(f"raw event log: {self.event_log}")
        add("")
        add("REQUESTED")
        add(f"  {self.request or '(no request recorded)'}")
        for item in self.criteria:
            add(f"  criterion: {item}")
        add("")
        add(
            "PROVIDER  "
            + ", ".join(f"{k}={v}" for k, v in self.provider.items() if v not in (None, ""))
        )
        add("")
        add(f"CHANGED FILES ({len(self.changed_files)})")
        for item in self.changed_files:
            add(f"  {item['path']}  {item.get('sha256') or 'deleted'}")
        changes = self.sections.get("changes")
        if changes:
            for kind in ("added", "changed", "renamed", "removed"):
                if changes[kind]:
                    add(f"  functions {kind}: {', '.join(changes[kind])}")
            for kind in ("unsupported", "unparsable"):
                if changes[kind]:
                    add(f"  UNVERIFIED, {kind}: {', '.join(changes[kind])}")
        else:
            add("  function-level analysis: not recorded")
        add("")
        add("DUPLICATE CANDIDATES")
        dup = self.sections.get("duplicates")
        if dup is None:
            add("  not recorded")
        else:
            add(
                f"  status {dup['status']} (registry at {dup['indexed_commit'] or 'nothing indexed'})"
            )
            for flag in dup["flags"]:
                add(f"  {flag['function']}: {flag['status']}")
                for c in flag["candidates"]:
                    add(f"    {c['kind']} {c['strength']}  {c['key']}  {c['reason']}")
            for item in dup["overrides"]:
                add(f"  owner override: {item}")
            for item in dup["rejected"]:
                add(f"  refused: {item}")
        add("")
        add("CONTRACT")
        contracts = self.sections.get("contracts")
        if contracts is None:
            add("  not recorded")
        else:
            add(f"  checked: {', '.join(contracts['checked']) or 'none'}")
            for gap in contracts["gaps"]:
                add(f"  gap: {gap['function']} [{gap['item']}] {gap['reason']}")
        eff = self.sections.get("effectiveness")
        if eff:
            for item in eff["results"]:
                add(
                    f"  tests for {item['function']}: {item['status']} ({item['killed']}/{item['tried']} breakages caught)"
                )
        add("")
        add(f"TESTS RUN ({len(self.checks)})")
        for check in self.checks:
            word = "PASS" if check["passed"] else "FAIL"
            note = f"  {'; '.join(check['notes'])}" if check["notes"] else ""
            add(
                f"  {word} {check['check_id']}: {' '.join(check['argv'])}  exit {check['exit_code']}{note}"
            )
            if check["tree_hash"] != self.tree_hash:
                add("    ran against a different tree than the one captured")
        add("")
        add("CLAIMS")
        for claim in self.claims:
            add(f"  {claim['status'].upper()}: {claim['text']}")
            if claim["status"] != "verified":
                for reason in claim["reasons"]:
                    add(f"    - {reason}")
        if not self.claims:
            add("  no completion claim recorded")
        add("")
        add("APPROVALS")
        for item in self.approvals:
            add(f"  {item['what']}")
        if not self.approvals:
            add("  none recorded")
        add("")
        add("ATTEMPTS")
        for item in self.attempts:
            add(
                f"  attempt {item['attempt']}: provider {item.get('stop_reason') or 'unknown'}, "
                f"verdict {item.get('verdict') or 'not recorded'}"
            )
        if self.stop:
            add(f"  STOPPED: {self.stop['stop_reason']}: {self.stop['detail']}")
        add("")
        add(
            "SPEND (billed, measured and estimated are different things and are not added together)"
        )
        for line in self.spend["lines"]:
            add(f"  {line}")
        add("")
        add("VERDICT")
        if verdict is None:
            add("  not recorded: this run is unverified")
        else:
            add(f"  {verdict['outcome']} for tree {verdict['tree_hash']}")
            for gate in verdict["gates"]:
                if gate["state"] != "pass":
                    add(f"  {gate['name']}: {gate['state']}: {gate['detail']}")
            for name in verdict["waived"]:
                add(f"  {name}: waived by the owner")
            for item in verdict["rejected"]:
                add(f"  waiver refused: {item}")
        add("")
        add("THIS VIEW DOES NOT SHOW")
        for item in self.limits:
            add(f"  - {item}")
        add("  - The record detects: " + "; ".join(DETECTS) + ".")
        add(
            "  - Without an anchored head it cannot detect: "
            + "; ".join(CANNOT_DETECT_UNANCHORED)
            + "."
        )
        return "\n".join(lines)


def _dicts(record: RunRecord, kind: str) -> list[dict[str, Any]]:
    """Payloads of ``kind`` that are objects; anything else in the record is ignored here, not guessed at."""
    return [p for p in record.payloads(kind) if isinstance(p, dict)]


def _latest(record: RunRecord) -> dict[str, dict[str, Any] | None]:
    found: dict[str, dict[str, Any] | None] = {name: None for name in SECTIONS}
    for payload in _dicts(record, "note"):
        section = payload.get("review")
        if section in found:
            found[section] = payload
    return found


def _spend(record: RunRecord) -> dict[str, Any]:
    entries = record.payloads("usage")
    tokens: list[int] = []
    estimated: list[float] = []
    billed: list[float] = []
    for entry in entries:
        measured = entry.get("measured") if isinstance(entry.get("measured"), dict) else {}
        known = [v for v in measured.values() if isinstance(v, int)]
        if known:
            tokens.append(sum(known))
        usd = (
            (entry.get("estimated") or {}).get("usd")
            if isinstance(entry.get("estimated"), dict)
            else None
        )
        if isinstance(usd, (int, float)):
            estimated.append(float(usd))
        paid = (
            (entry.get("billed") or {}).get("usd")
            if isinstance(entry.get("billed"), dict)
            else None
        )
        if isinstance(paid, (int, float)):
            billed.append(float(paid))
    n = len(entries)

    def line(label: str, values: list[Any], total: Any) -> str:
        return f"{label}: {total if values else 'unknown'} (known for {len(values)} of {n})"

    return {
        "entries": n,
        "measured_tokens": sum(tokens) if tokens else None,
        "estimated_usd": round(sum(estimated), 6) if estimated else None,
        "billed_usd": round(sum(billed), 6) if billed else None,
        "bases": sorted(
            {
                e["estimated"].get("basis")
                for e in entries
                if isinstance(e.get("estimated"), dict) and e["estimated"].get("basis")
            }
        ),
        "lines": [
            line("measured tokens", tokens, sum(tokens)),
            line("estimated usd", estimated, round(sum(estimated), 6)),
            line("billed usd", billed, round(sum(billed), 6)),
        ],
    }


def _approval_lines(entries: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Every denial by name, and the allowed tool calls as a count; the record holds each one."""
    lines: list[dict[str, str]] = []
    allowed = 0
    for entry in entries:
        if "allow" not in entry:
            lines.append({"what": json.dumps(entry, sort_keys=True, default=str)})
        elif entry["allow"]:
            allowed += 1
        else:
            target = entry.get("input") if isinstance(entry.get("input"), dict) else {}
            where = target.get("file_path") or target.get("path") or target.get("command") or ""
            lines.append(
                {
                    "what": f"DENIED {entry.get('tool')} {where}: {entry.get('reason')} "
                    f"(decided by {entry.get('decided_by')})"
                }
            )
    if allowed:
        lines.append({"what": f"{allowed} tool call(s) allowed by Studio policy"})
    return lines


def _check_view(check: dict[str, Any]) -> dict[str, Any]:
    return {
        "check_id": str(check.get("check_id")),
        "argv": [str(a) for a in check.get("argv", [])],
        "purpose": check.get("purpose", ""),
        "covers": list(check.get("covers", [])),
        "tree_hash": check.get("tree_hash"),
        "exit_code": check.get("exit_code"),
        "passed": bool(check.get("passed")),
        "notes": [str(n) for n in check.get("notes", [])],
        "isolation": check.get("isolation"),
    }


#: What building a view raises on an entry whose hash is right and whose contents are not shaped as Studio writes them.
_MISSHAPED = (
    KeyError,
    TypeError,
    AttributeError,
    ValueError,
    IndexError,
    OverflowError,
    RecursionError,
)


def build_view(record: RunRecord) -> ReviewView:
    """The view of ``record``. A record whose entries verify but are not shaped as Studio writes them (rewritten with its
    hashes recomputed, which only an anchor can tell from the original) is shown as unreadable, not as a traceback: one
    such record must not stop ``list`` from showing every other run."""
    try:
        return _build_view(record)
    except _MISSHAPED as exc:
        blank = RunRecord([], record.chain, "unreadable", record.missing, None, record.path)
        view = _build_view(blank)
        return replace(
            view,
            chain=f"{view.chain}; its entries are not shaped as Studio writes them "
            f"({type(exc).__name__}: {exc}), so none was read",
            event_log="not checked: the record is unreadable",
        )


def _build_view(record: RunRecord) -> ReviewView:
    if record.status == "tampered":
        # What a record that does not verify holds is not read: its entries can have any shape, and a reader that
        # trusted one would fail on it instead of saying the record is tampered. The chain statement is the finding.
        record = RunRecord([], record.chain, record.status, record.missing, None, record.path)
    sections = _latest(record)
    capture = record.capture() or {}
    requests = _dicts(record, "request")
    criteria = record.payloads("criteria")
    providers = _dicts(record, "provider")
    attempts: dict[int, dict[str, Any]] = {}
    stop: dict[str, Any] | None = None
    for item in providers:
        if "attempt" in item:
            attempts.setdefault(item["attempt"], {"attempt": item["attempt"]})["stop_reason"] = (
                item.get("stop_reason")
            )
        elif item.get("stop_reason") in ("retry_limit", "budget_exceeded", "interrupted"):
            stop = item
    for item in _dicts(record, "note"):
        if "review" not in item and "attempt" in item and "verdict" in item:
            attempts.setdefault(item["attempt"], {"attempt": item["attempt"]})["verdict"] = item[
                "verdict"
            ]
    first = next(
        (p for p in reversed(providers) if p.get("version")), providers[0] if providers else {}
    )
    approvals = _approval_lines(_dicts(record, "approval"))
    verdict = sections["verdict"]
    if verdict:
        approvals += [{"what": f"gate exception used: {name}"} for name in verdict["waived"]]
    dup = sections["duplicates"]
    if dup:
        approvals += [{"what": f"duplicate override: {name}"} for name in dup["overrides"]]
    return ReviewView(
        run_status=record.status,
        chain=record.chain.statement(),
        head=record.chain.head,
        missing_kinds=record.missing,
        event_log=(
            (verify_event_log(record) or verify_log_artifacts(record))
            if record.status != "tampered"
            else "not checked: the record is tampered"
        ),
        request=str(requests[-1].get("prompt", "")) if requests else "",
        criteria=(
            [str(c) for c in criteria[-1]] if criteria and isinstance(criteria[-1], list) else []
        ),
        provider={
            k: first.get(k) for k in ("name", "version", "model", "permission_mode", "isolation")
        },
        tree_hash=record.tree_hash,
        changed_files=capture_files(capture),
        sections=sections,
        checks=[_check_view(c) for c in _dicts(record, "check")],
        claims=[
            {"claim_id": c.claim_id, "text": c.text, "status": c.status, "reasons": list(c.reasons)}
            for c in evaluate_claims(record)
        ],
        approvals=approvals,
        attempts=[attempts[k] for k in sorted(attempts)],
        stop=stop,
        spend=_spend(record),
    )
