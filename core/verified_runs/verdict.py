"""The verdict on a run: PASS, PASS_BY_EXCEPTION, FAIL or UNVERIFIED, bound to the tree it is about (work order 0db2a9e5).

Each concern is a gate with a state: ``pass``, ``fail`` (the evidence shows a problem) or ``unverified`` (the evidence
needed to decide is missing). The verdict is the worst state: any fail is FAIL, otherwise any unverified is UNVERIFIED,
otherwise PASS. Nothing here treats the agent's saying it finished as evidence.

EXCEPTIONS. An owner may waive a gate whose state is ``unverified`` and which is marked waivable, with an approval made
by ``approvals.OwnerApprovals`` for exactly this run, gate and tree. A waived run is PASS_BY_EXCEPTION and the waiver is
listed in the verdict. Never waivable: a record that fails to verify, a provider path that was not mediated, a check that
failed, a claim the evidence contradicts, evidence for another tree, and a run stopped by a budget or retry cap.

WHAT A PASS MEANS. The checks recorded for this tree passed, every claim is linked to observed files and a passing check,
and the gates below hold. It does not mean the code is correct; the verdict text never says it does.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

from core.verified_runs.approvals import OwnerApproval, OwnerApprovals
from core.verified_runs.contract import ContractReport, Gap
from core.verified_runs.diagnostics import Diagnostic, DiagnosticsReport
from core.verified_runs.duplicates import DuplicateReport
from core.verified_runs.egress import egress_problem, egress_requested
from core.verified_runs.evidence import (
    EvidenceTreeMismatch,
    RunRecord,
    capture_files,
    evaluate_claims,
    require_tree,
    verify_event_log,
    verify_log_artifacts,
)
from core.verified_runs.isolation import PromotionRequest
from core.verified_runs.mutation import Effectiveness
from core.verified_runs.probe import probe_problem, probe_requested
from core.verified_runs.pyfunctions import ChangeSet
from core.verified_runs.telemetry import verify_telemetry

PASS, PASS_BY_EXCEPTION, FAIL, UNVERIFIED = "PASS", "PASS_BY_EXCEPTION", "FAIL", "UNVERIFIED"

_UNFINISHED = (
    "timeout",
    "stopped",
    "provider_error",
    "process_failed",
    "protocol_error",
    "interrupted",
)
_CAPPED = ("budget_exceeded", "retry_limit")


@dataclass(frozen=True)
class Gate:
    name: str
    state: str  # pass | fail | unverified
    detail: str = ""
    waivable: bool = False


@dataclass
class Verdict:
    outcome: str
    tree_hash: str
    gates: list[Gate]
    waived: list[str] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)

    def promotion_request(self) -> PromotionRequest:
        return PromotionRequest(outcome=self.outcome, tree_hash=self.tree_hash)

    def summary(self) -> str:
        lines = [f"{self.outcome} for tree {self.tree_hash}"]
        for gate in self.gates:
            if gate.state != "pass":
                lines.append(f"- {gate.name}: {gate.state}: {gate.detail}")
        for name in self.waived:
            lines.append(f"- {name}: waived by the owner")
        return "\n".join(lines)

    def failure_context(self, max_chars: int = 1200) -> str:
        """The smallest account of what to fix, for the provider: gates that are not passing and why, nothing else."""
        lines = [
            f"{g.name}: {g.detail}"
            for g in self.gates
            if g.state != "pass" and g.name not in self.waived
        ]
        text = "\n".join(lines) or "nothing outstanding"
        return text if len(text) <= max_chars else text[: max_chars - 15] + "\n...[truncated]"


def exception_subject(run_id: str, gate: str, tree_hash: str) -> dict[str, str]:
    return {"kind": "gate_exception", "run_id": run_id, "gate": gate, "tree_hash": tree_hash}


# ---- gate builders ----------------------------------------------------------------------------------------------


def gate_provider(record: RunRecord) -> Gate:
    found = record.payloads("provider")
    if not found:
        return Gate("provider_run", "unverified", "the record names no provider run", True)
    reason = found[-1].get("stop_reason")
    detail = found[-1].get("detail") or ""
    if reason == "completed":
        isolation = found[-1].get("isolation")
        if isolation not in {"docker-no-mount", "wsl-bwrap-workspace-only", "brokered-api"}:
            return Gate(
                "provider_run",
                "fail",
                f"the completed provider was not contained ({isolation or 'unknown'})",
            )
        return Gate(
            "provider_run",
            "pass",
            "the provider ran under Studio's mediation and finished its turn",
        )
    if reason == "unmediated":
        return Gate("provider_run", "fail", f"the provider path could not be mediated: {detail}")
    if reason in _CAPPED:
        return Gate("provider_run", "fail", f"the run was stopped by a cap ({reason}): {detail}")
    if reason in _UNFINISHED:
        return Gate(
            "provider_run",
            "unverified",
            f"the run did not finish ({reason}); the tree is partial work",
            True,
        )
    return Gate(
        "provider_run",
        "unverified",
        f"the run's stop reason is {reason!r}, which this verdict does not know",
        True,
    )


def gate_evidence(record: RunRecord) -> Gate:
    if record.status == "tampered":
        return Gate("evidence_record", "fail", record.chain.statement())
    problem = (
        verify_event_log(record) if record.payloads("event_log") else None
    ) or verify_log_artifacts(record)
    problem = problem or verify_telemetry(record)
    if problem:
        return Gate("evidence_record", "fail", problem)
    if record.status == "incomplete":
        return Gate(
            "evidence_record",
            "unverified",
            "the record is missing: " + ", ".join(record.missing),
            True,
        )
    return Gate("evidence_record", "pass", record.chain.statement())


def gate_egress(record: RunRecord) -> Gate | None:
    """The provider's network scope: None when the run asked for none, otherwise fail on a refused or unrecorded attempt.

    Not waivable: a provider that tried to reach outside its scope is not a run whose result can be trusted to have
    stayed inside it, and an owner exception cannot make the attempt not have happened.
    """
    if not egress_requested(record):
        return None
    problem = egress_problem(record)
    if problem is not None:
        return Gate("egress", problem[0], problem[1])
    return Gate(
        "egress", "pass", "every network attempt of the provider was inside its allowed scope"
    )


def gate_probe(record: RunRecord) -> Gate | None:
    """The live probe: None when none was planned; otherwise fail on a server error, an auth bypass or a probe that did not run.

    Not waivable: an app that answers 5xx, or lets an unauthenticated request through where the plan says it must be
    refused, is the defect the probe exists to find, and an owner exception cannot make the response not have happened.
    """
    if not probe_requested(record):
        return None
    problem = probe_problem(record)
    if problem is not None:
        return Gate("live_probe", problem[0], problem[1])
    return Gate(
        "live_probe",
        "pass",
        "every planned request got an acceptable answer from the app on this tree",
    )


def gate_tree(record: RunRecord, tree_hash: str) -> Gate:
    try:
        require_tree(record, tree_hash)
    except EvidenceTreeMismatch as exc:
        return Gate("tree_binding", "fail", str(exc))
    except (
        Exception
    ) as exc:  # a tampered record is reported by gate_evidence; here it is simply not bound
        return Gate("tree_binding", "fail", f"the record cannot be bound to the tree: {exc}")
    return Gate("tree_binding", "pass", "the evidence is bound to this tree")


def gate_checks(record: RunRecord) -> Gate:
    checks = [c for c in record.payloads("check") if c.get("tree_hash") == record.tree_hash]
    stale = len(record.payloads("check")) - len(checks)
    if not checks:
        extra = f" ({stale} recorded for other trees were not counted)" if stale else ""
        return Gate(
            "checks",
            "unverified",
            "no verification result was recorded for this tree" + extra,
            True,
        )
    failed = [c for c in checks if not c.get("passed")]
    if failed:
        names = ", ".join(
            f"{c['check_id']} ({'; '.join(c.get('notes') or []) or 'exit ' + str(c.get('exit_code'))})"
            for c in failed
        )
        return Gate("checks", "fail", f"checks that did not pass: {names}")
    return Gate("checks", "pass", f"{len(checks)} check(s) passed on this tree")


def gate_change(record: RunRecord) -> Gate:
    """A run that left the tree as it found it has nothing to verify, whatever it said it did.

    The checks pass on the unchanged base, and promotion would write an empty commit. The owner may still waive this
    when no change was wanted.
    """
    cap = record.capture()
    if cap is None:
        return Gate("change", "unverified", "the record has no capture to read", True)
    if capture_files(cap):
        return Gate("change", "pass", "the run changed the tree")
    return Gate(
        "change",
        "unverified",
        "the run changed no file: its tree is the base commit's, so there is nothing for the checks to say about "
        "the request",
        True,
    )


def gate_check_isolation(record: RunRecord) -> Gate:
    """No run may be admitted on results from provider code executed on the owner host."""
    if record.status == "tampered":
        return Gate("check_isolation", "fail", "the check record is tampered")
    if record.status != "complete":
        return Gate("check_isolation", "unverified", "the check record is incomplete")
    checks = [c for c in record.payloads("check") if c.get("tree_hash") == record.tree_hash]
    if not checks:
        return Gate("check_isolation", "unverified", "no isolated verification was recorded")
    unsafe = [
        c.get("check_id", "unknown")
        for c in checks
        if c.get("isolation") not in {"docker-no-mount", "wsl-bwrap-no-network"}
    ]
    if unsafe:
        return Gate("check_isolation", "fail", "unisolated checks: " + ", ".join(unsafe))
    return Gate("check_isolation", "pass", "all checks ran without host mounts or network")


def gate_claims(record: RunRecord) -> Gate:
    results = evaluate_claims(record)
    if not results:
        return Gate("claims", "pass", "the run made no completion claims")
    contradicted = [r for r in results if r.status == "contradicted"]
    if contradicted:
        return Gate(
            "claims",
            "fail",
            "contradicted by the evidence: "
            + "; ".join(f"{r.claim_id} ({'; '.join(r.reasons)})" for r in contradicted),
        )
    unverified = [r for r in results if r.status == "unverified"]
    if unverified:
        return Gate(
            "claims",
            "unverified",
            "no observed verification for: "
            + "; ".join(f"{r.claim_id} ({'; '.join(r.reasons)})" for r in unverified),
            True,
        )
    return Gate(
        "claims", "pass", f"{len(results)} claim(s) linked to observed files and passing checks"
    )


def gate_ignored(record: RunRecord) -> Gate:
    """Files git ignores that the run left behind are not in the tree the checks ran on, so they are not verified.

    Studio removes them before the checks run, so a pass is a pass on the captured tree alone. They are still a file
    change the tree does not show, which is what a provider hiding work from capture would produce.
    """
    cap = record.capture()
    if cap is None:
        return Gate("ignored_files", "unverified", "the record has no capture to read", True)
    ignored = cap.get("ignored_paths") or []
    if not ignored:
        return Gate("ignored_files", "pass", "the run left no file that git ignores")
    more = " ..." if cap.get("ignored_truncated") or len(ignored) > 10 else ""
    return Gate(
        "ignored_files",
        "unverified",
        "the run left files git ignores; they were removed before the checks and are not in the verified tree: "
        + ", ".join(ignored[:10])
        + more,
        True,
    )


def gate_analysis(changes: ChangeSet) -> Gate:
    if changes.verified:
        return Gate("change_analysis", "pass", "every changed file was analysed")
    files = [*changes.unsupported, *changes.unparsable]
    return Gate(
        "change_analysis",
        "unverified",
        "function-level analysis does not cover: "
        + ", ".join(files[:10])
        + (" ..." if len(files) > 10 else ""),
        True,
    )


def gate_duplicates(report: DuplicateReport | None) -> Gate:
    if report is None:
        return Gate("duplicates", "unverified", "the duplicate check was not run", True)
    if report.status == "UNVERIFIED":
        return Gate("duplicates", "unverified", report.detail, True)
    if report.status == "FLAGGED":
        open_flags = [f for f in report.flags if f.status == "open"]
        return Gate(
            "duplicates",
            "fail",
            "unresolved likely duplicates: "
            + "; ".join(f"{f.key} ({f.detail})" for f in open_flags),
        )
    return Gate(
        "duplicates",
        "pass",
        "no likely duplicate, or every flag resolved"
        + (f"; owner overrides: {', '.join(report.overrides)}" if report.overrides else ""),
    )


def _shown(found: list[Diagnostic]) -> str:
    return "; ".join(str(d) for d in found[:5]) + (
        f"; and {len(found) - 5} more" if len(found) > 5 else ""
    )


def gate_reference_integrity(report: DiagnosticsReport | None) -> Gate | None:
    """A change that refers to something that is not there (an import, a name, a member) fails at once.

    None when no language tool ran: this evidence is added where a tool is installed and is not required.
    """
    if report is None or not report.ran:
        return None  # a tool that did not finish is the ``diagnostics`` gate's to report
    if report.new_references:
        return Gate(
            "reference_integrity",
            "fail",
            f"the change introduced {len(report.new_references)} unresolved import(s) or name(s): "
            + _shown(report.new_references),
        )
    return Gate(
        "reference_integrity",
        "pass",
        "no new unresolved import or name (" + ", ".join(report.ran) + ")",
    )


def gate_diagnostics(report: DiagnosticsReport | None) -> Gate | None:
    """New type errors fail; a tool that could not answer for this change leaves the run unverified."""
    if report is None or report.empty:
        return None
    if report.new_type_errors:
        return Gate(
            "diagnostics",
            "fail",
            f"the change introduced {len(report.new_type_errors)} error(s): "
            + _shown(report.new_type_errors),
        )
    if report.problems:
        return Gate("diagnostics", "unverified", "; ".join(report.problems[:3]), True)
    return Gate("diagnostics", "pass", "no new error (" + ", ".join(report.ran) + ")")


def gate_contracts(report: ContractReport | None, extra: Iterable[Gap] = ()) -> Gate:
    """Contract, plan and mapped-test gaps (plus properties that could not be run) leave the run unverified."""
    if report is None:
        return Gate("contracts", "unverified", "behavior contracts were not checked", True)
    gaps = [*report.gaps, *extra]
    if not gaps:
        return Gate(
            "contracts",
            "pass",
            f"{len(report.checked)} function(s) have a contract, mapped tests and a plan",
        )
    shown = "; ".join(str(g) for g in gaps[:5]) + (
        f"; and {len(gaps) - 5} more" if len(gaps) > 5 else ""
    )
    return Gate("contracts", "unverified", f"{len(gaps)} gap(s): {shown}", True)


def gate_effectiveness(results: Iterable[Effectiveness]) -> Gate:
    """A mapped test counts only if it failed on a deliberately broken version of its function."""
    results = list(results)
    unavailable = [r for r in results if r.status == "isolation_unavailable"]
    if unavailable:
        return Gate(
            "test_effectiveness",
            "fail",
            "isolated mutation checks could not run: "
            + "; ".join(f"{r.function} ({r.detail})" for r in unavailable),
        )
    broken = [r for r in results if r.status == "baseline_failed"]
    if broken:
        return Gate(
            "test_effectiveness",
            "fail",
            "mapped tests fail on the unchanged function: " + ", ".join(r.function for r in broken),
        )
    weak = [r for r in results if r.status in ("ineffective", "no_mutants")]
    if weak:
        return Gate(
            "test_effectiveness",
            "unverified",
            "mapped tests not shown able to fail for: "
            + "; ".join(f"{r.function} ({r.detail})" for r in weak),
            True,
        )
    if not results:
        return Gate("test_effectiveness", "pass", "no function had mapped tests to measure")
    return Gate(
        "test_effectiveness",
        "pass",
        f"mapped tests failed on a broken version of each of {len(results)} function(s)",
    )


# ---- the decision -----------------------------------------------------------------------------------------------


def decide(
    gates: Iterable[Gate],
    tree_hash: str,
    run_id: str = "",
    exceptions: dict[str, OwnerApproval] | None = None,
    approvals: OwnerApprovals | None = None,
) -> Verdict:
    all_gates = list(gates)
    waived: list[str] = []
    rejected: list[str] = []
    for gate in all_gates:
        approval = (exceptions or {}).get(gate.name)
        if approval is None:
            continue
        if gate.state != "unverified" or not gate.waivable:
            rejected.append(f"{gate.name}: a {gate.state} gate that cannot be waived")
        elif approvals is None or not approvals.verify(
            approval, exception_subject(run_id, gate.name, tree_hash)
        ):
            rejected.append(f"{gate.name}: not an owner approval for this run and tree")
        else:
            waived.append(gate.name)
    live = [g for g in all_gates if g.name not in waived]
    if any(g.state == "fail" for g in live):
        outcome = FAIL
    elif any(g.state == "unverified" for g in live):
        outcome = UNVERIFIED
    elif waived:
        outcome = PASS_BY_EXCEPTION
    else:
        outcome = PASS
    return Verdict(outcome, tree_hash, all_gates, waived, rejected)
