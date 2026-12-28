"""One Studio-managed task from request to verdict.

This is the entry point the pieces were built for: it creates the run's own clone, starts the provider through an
adapter under Studio's policy, and after every attempt captures the tree, runs the named checks, writes the claim, the
analysis, the duplicate and contract reports and the verdict into the evidence record. Nothing here reads a hook, and
nothing moves the target branch unless the caller asks for promotion and the verdict is a pass for the exact tree.

It is provider-neutral: it takes any adapter that implements ``providers.base`` (the Claude Code adapter, a scripted
adapter in a test, a later API adapter).
"""

from __future__ import annotations

import json
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from core.verified_runs.approvals import OwnerApproval, OwnerApprovals
from core.verified_runs.check_runner import CheckError, not_run_payload, pytest_argv, run_check
from core.verified_runs.context_packet import ContextTarget, build_context, cache_path
from core.verified_runs.contract import (
    Contract,
    ContractReport,
    Gap,
    check_contracts,
    is_test_file,
    parse_contracts,
)
from core.verified_runs.diagnostics import check_diagnostics
from core.verified_runs.duplicates import DuplicateReport, Registry, check_duplicates
from core.verified_runs.evidence import (
    RecordRewrittenAfterPromotion,
    record_promotion,
    EvidenceTampered,
    EvidenceStore,
    LogArtifacts,
    catalog_payload,
    log_raw_lines,
    observe_capture,
    read_record,
)
from core.verified_runs.isolation import (
    Capture,
    IsolationError,
    RunWorkspace,
    _git_env,
    create_run_workspace,
    PromotionRefused,
    promote,
    remove_workspace,
    restore,
)
from core.verified_runs.local_model import LocalModelSettings, LocalSummarizer
from core.verified_runs.mutation import (
    Effectiveness,
    measure_effectiveness,
    passes_without_the_change,
)
from core.verified_runs.proc import keep_full_logs
from core.verified_runs.property_checks import run_properties
from core.verified_runs.protected_checks import (
    DEFAULT_IMAGE,
    IsolationUnavailable,
    links_in,
    preflight_isolation,
)
from core.verified_runs.providers.base import (
    DEFAULT_PROTECTED_NAMES,
    Policy,
    ProviderAdapter,
    RunOutcome,
    WorkspacePolicy,
)
from core.verified_runs.pyfunctions import analyze_capture, decode_source
from core.verified_runs.egress import record_egress
from core.verified_runs.probe import ProbeSpec, run_probe
from core.verified_runs.review import ReviewView, build_view, record_review_inputs
from core.verified_runs.runtime_defaults import DEFAULT_ISOLATION_BACKEND
from core.verified_runs.task_loop import TaskBudget, TaskResult, run_task
from core.verified_runs.telemetry import record_telemetry
from core.verified_runs.verdict import (
    Gate,
    Verdict,
    decide,
    gate_analysis,
    gate_change,
    gate_checks,
    gate_check_isolation,
    gate_claims,
    gate_contracts,
    gate_diagnostics,
    gate_duplicates,
    gate_effectiveness,
    gate_egress,
    gate_evidence,
    gate_probe,
    gate_provider,
    gate_ignored,
    gate_reference_integrity,
    gate_tree,
)

#: Where the provider is asked to write its contracts. The harness reads it from the captured tree.
CONTRACTS_PATH = "studio-contracts.json"


@dataclass(frozen=True)
class CheckSpec:
    check_id: str
    argv: tuple[str, ...]
    covers: tuple[str, ...] = ()
    purpose: str = ""
    timeout_s: float = 300.0


def check_spec(check_id: str, argv: Sequence[str], purpose: str = "") -> CheckSpec:
    """A check from a command line, built the same way for every caller.

    A command that starts with ``pytest`` runs under the interpreter, with the verbosity and colour options Studio
    reads the result by: a caller's own ``-qq`` would otherwise make pytest print no summary and the check read as
    failed. The CLI and the HTTP API both come here, so one command means the same check from either.
    """
    words = tuple(argv)
    if words and words[0] == "pytest":
        words = tuple(pytest_argv(*words[1:]))
    return CheckSpec(check_id, words, purpose=purpose)


@dataclass
class TaskSpec:
    request: str
    criteria: list[str] = field(default_factory=list)
    checks: list[CheckSpec] = field(default_factory=list)
    budget: TaskBudget = field(default_factory=TaskBudget)
    model: str | None = None
    check_image: str = DEFAULT_IMAGE
    check_backend: str = DEFAULT_ISOLATION_BACKEND
    wsl_distro: str = "Ubuntu"
    target_branch: str | None = None
    #: Build the run's clone from a copy-on-write copy of the target's objects where the file system allows it.
    fast_clone: bool = False
    contracts_path: str = CONTRACTS_PATH
    require_contracts: bool = True
    #: Run pyright, tsc and cargo check (those that are installed) on the base and final trees and fail the run on
    #: an unresolved import or name it introduced.
    diagnostics: bool = True
    #: Start the app in a throwaway no-network worker and send planned requests to it (see ``probe``).
    probe: ProbeSpec | None = None
    #: {function key: {candidate key: reason}} -- the agent's recorded reasons for keeping a near duplicate.
    justifications: dict[str, dict[str, str]] = field(default_factory=dict)
    prices_per_million: dict[str, float] | None = None
    catalog_versions: dict[str, str] | None = None
    #: Symbols the task is about. When ``ds-rs`` is available the first prompt carries a bounded context packet for each
    #: (their source, callees, callers, tests); with none, or without the binary, the prompt is the request alone.
    context_targets: list[ContextTarget] = field(default_factory=list)
    #: OFF unless a model is named. When on, a retry prompt also carries a local model's summary of what the failing
    #: checks printed (see ``local_model``); it never touches a verdict.
    local_model: LocalModelSettings = field(default_factory=LocalModelSettings)


@dataclass
class SessionResult:
    run_id: str
    task: TaskResult
    record_path: Path
    #: The record's head hash. Keep it somewhere the provider and this machine's run folder cannot write.
    head: str
    view: ReviewView
    workspace: RunWorkspace
    promoted_commit: str | None = None
    #: Why a requested promotion did not happen (the target had uncommitted changes, the branch moved...). The run
    #: itself finished and is recorded; this is the one thing the caller must still be told.
    promotion_refused: str | None = None

    @property
    def verdict(self) -> Verdict | None:
        return self.task.verdict


def contract_instructions(spec: TaskSpec) -> str:
    """What the provider is told about contracts. Without it a provider cannot know the file is wanted."""
    if not spec.require_contracts:
        return ""
    return (
        "\n\nFor every function you add or change in non-test code, write a contract to "
        f"{spec.contracts_path}, as JSON: "
        '{"contracts": [{"function": "path.py::name", "summary": "<15-400 characters: what it must do>", '
        '"behaviors": [{"id": "b1", "text": "<one behavior>", "tests": ["tests/test_x.py::test_name"]}], '
        '"plan": {"checks": [{"check": "tests/test_x.py::test_name", "covers": ["b1"], '
        '"oracle": "<what decides pass or fail>"}]}}]}. '
        "Each mapped test must exist in the tree and contain an assertion that can fail."
    )


def _show(workspace: RunWorkspace, commit: str, rel: str) -> str | None:
    done = subprocess.run(
        ["git", "show", f"{commit}:{rel}"],
        cwd=str(workspace.path),
        capture_output=True,
        env=_git_env(),
    )
    return decode_source(done.stdout) if done.returncode == 0 else None


def _contracts(
    spec: TaskSpec, workspace: RunWorkspace, cap: Capture
) -> tuple[dict[str, Contract], list[Gap]]:
    text = _show(workspace, cap.commit, spec.contracts_path)
    if text is None:
        return {}, []
    try:
        return parse_contracts(json.loads(text))
    except (ValueError, RecursionError) as exc:  # the second: nested deeper than the parser reads
        return {}, [
            Gap(
                spec.contracts_path,
                "contract",
                f"the contracts file is not valid JSON, or is nested too deep to read: {type(exc).__name__}",
            )
        ]


def _effectiveness(
    contracts: dict[str, Contract],
    report: ContractReport,
    workspace: Path,
    check_image: str,
    check_backend: str = "docker",
    wsl_distro: str = "Ubuntu",
) -> list[Effectiveness]:
    """Measure only the contracts whose gaps are closed: a test that does not exist cannot be shown able to fail."""
    open_functions = {g.function for g in report.gaps}
    results = []
    for key in report.checked:
        contract = contracts.get(key)
        if contract is None or key in open_functions or is_test_file(key.partition("::")[0]):
            continue
        tests = sorted({t for b in contract.behaviors for t in b.tests})
        if tests:
            results.append(
                measure_effectiveness(
                    workspace,
                    key,
                    tests,
                    isolated=True,
                    check_image=check_image,
                    check_backend=check_backend,
                    wsl_distro=wsl_distro,
                )
            )
    return results


def _unproven_test_gaps(
    contracts: dict[str, Contract],
    report: ContractReport,
    workspace: RunWorkspace,
    check_image: str,
    check_backend: str = "docker",
    wsl_distro: str = "Ubuntu",
    *,
    isolated: bool = True,
) -> list[Gap]:
    """A new mapped test that still passes on the base implementation is a contract gap."""
    open_functions = {g.function for g in report.gaps}
    gaps: list[Gap] = []
    for key in report.checked:
        contract = contracts.get(key)
        if contract is None or key in open_functions or is_test_file(key.partition("::")[0]):
            continue
        tests = sorted({t for b in contract.behaviors for t in b.tests})
        if not tests:
            continue
        for test_id, reason in passes_without_the_change(
            workspace.path,
            workspace.base_commit,
            key,
            tests,
            isolated=isolated,
            check_image=check_image,
            check_backend=check_backend,
            wsl_distro=wsl_distro,
        ):
            gaps.append(Gap(key, test_id, reason))
    return gaps


def _require_anchored(store: EvidenceStore) -> None:
    """The file must still end at the hash this process last wrote. Code a check started (a process that outlived the
    check) can rewrite the record after the last append; this is where that is noticed."""
    report = read_record(store.path, expected_head=store.written_head).chain
    if not report.ok:
        raise EvidenceTampered(
            "the record no longer matches what this run wrote: " + report.statement()
        )


def run_verified_task(
    target_repo: Path,
    home: Path,
    spec: TaskSpec,
    adapter: ProviderAdapter,
    *,
    registry: Registry | None = None,
    owner: OwnerApprovals | None = None,
    overrides: dict[str, OwnerApproval] | None = None,
    exceptions: dict[str, OwnerApproval] | None = None,
    policy: Policy | None = None,
    run_id: str | None = None,
    promote_on_pass: bool = False,
) -> SessionResult:
    """Run one task. ``home`` holds the runs (clones) and records; it must not be inside ``target_repo``."""
    run_id = run_id or uuid.uuid4().hex[:12]
    home = Path(home)
    if (spec.checks or spec.require_contracts) and spec.check_backend == "docker":
        try:
            preflight_isolation(spec.check_image)
        except IsolationUnavailable as exc:
            raise IsolationError(
                f"no attempt was started: the checks cannot run behind the required boundary ({exc})"
            ) from exc
    workspace = create_run_workspace(
        target_repo,
        home / "runs",
        run_id,
        target_branch=spec.target_branch,
        fast_clone=spec.fast_clone,
    )
    if (spec.checks or spec.require_contracts) and spec.check_backend != "docker":
        # Check the selected boundary before starting a paid provider attempt.
        try:
            preflight_isolation(
                spec.check_image,
                backend=spec.check_backend,
                wsl_distro=spec.wsl_distro,
                source=workspace.path,
                checks=[(check.argv, check.timeout_s) for check in spec.checks],
            )
        except Exception as exc:
            remove_workspace(workspace)
            if isinstance(exc, IsolationUnavailable):
                raise IsolationError(
                    f"no attempt was started: the checks cannot run behind the required boundary ({exc})"
                ) from exc
            raise
    if spec.checks or spec.require_contracts:
        links = links_in(workspace.path)
        if links:
            # The base itself holds a link, and every check refuses a source with one: the provider could not fix that.
            remove_workspace(workspace)
            raise IsolationError(
                "no attempt was started: the repository holds links, and the isolated checks refuse a source "
                f"that has any ({', '.join(links[:5])})"
            )
    store = EvidenceStore(home / "records" / run_id / "evidence.jsonl")
    store.append(
        "request",
        {
            "prompt": spec.request,
            "target_branch": workspace.target_branch,
            "target_repo": str(workspace.target_repo),
            "egress_allow": (
                list(adapter.egress.allow) if getattr(adapter, "egress", None) is not None else None
            ),
            "clone_method": workspace.clone_method,
            "probe": [p.id for p in spec.probe.probes] if spec.probe is not None else None,
        },
    )
    store.append("criteria", list(spec.criteria))
    store.append("catalog", catalog_payload(spec.catalog_versions))
    if registry is not None:
        registry.refresh(target_repo, workspace.base_commit)
    packet = build_context(
        workspace.path, spec.context_targets, cache=cache_path(home, workspace.target_repo)
    )
    if packet is not None:
        store.append("note", packet.evidence_payload())

    failing_output: dict[int, list[tuple[str, str]]] = {}
    summarizer = (
        LocalSummarizer(spec.local_model, lambda payload: store.append("note", payload))
        if spec.local_model.enabled
        else None
    )

    def evaluate(number: int, outcome: RunOutcome, cap: Capture) -> Verdict:
        log_name = f"raw-events-{number}.jsonl"
        log_raw_lines(store, outcome.raw_lines, name=log_name)
        record_telemetry(store, number, outcome.raw_lines, log_name)
        requested = {
            e.data["request_id"]: e.data.get("input")
            for e in outcome.events
            if e.kind == "approval_requested" and "request_id" in e.data
        }
        for event in outcome.events:
            if event.kind == "approval_answered":
                store.append(
                    "approval",
                    {
                        "attempt": number,
                        "request_id": event.data.get("request_id"),
                        "tool": event.data.get("tool"),
                        "input": requested.get(event.data.get("request_id")),
                        "allow": bool(event.data.get("allow")),
                        "reason": event.data.get("reason"),
                        "decided_by": event.data.get("decided_by"),
                    },
                )
        if outcome.egress_policy is not None:
            record_egress(store, number, outcome.egress_policy, outcome.egress_trace or "")
        observed = observe_capture(workspace, cap)
        store.append("capture", observed)
        ran: list[str] = []
        for check in spec.checks:
            was_run = True
            try:
                payload = run_check(
                    workspace.path,
                    check.argv,
                    check.check_id,
                    cap.tree_hash,
                    check.covers,
                    check.purpose,
                    check.timeout_s,
                    isolated=True,
                    check_image=spec.check_image,
                    check_backend=spec.check_backend,
                    wsl_distro=spec.wsl_distro,
                    base_commit=workspace.base_commit,
                )
            except CheckError as exc:
                # A check that could not run is a failed check. Recording it as a note would let the checks that did
                # run carry the verdict.
                payload = not_run_payload(check.check_id, check.argv, cap.tree_hash, str(exc))
                was_run = False
            finally:
                # A check runs code the provider may have written. Whatever it left in the clone, the next check and
                # the promotion see the captured tree and nothing else.
                restore(workspace, cap.commit)
            store.append("check", payload)
            if summarizer is not None and not payload.get("passed"):
                failing_output.setdefault(number, []).append(
                    (check.check_id, str(payload.get("output_tail") or ""))
                )
            if was_run:
                ran.append(check.check_id)
        if outcome.final_text.strip():
            store.append(
                "claim",
                {
                    "claim_id": f"attempt-{number}",
                    "text": outcome.final_text.strip()[:2000],
                    "tree_hash": cap.tree_hash,
                    "files": [f for f in observed["changed_files"] if f["sha256"] is not None],
                    "checks": ran,
                },
            )
        changes = analyze_capture(workspace, cap, ignore_paths=[spec.contracts_path])
        diagnostics = (
            check_diagnostics(workspace.path, workspace.base_commit, cap.commit, cap.changed_files)
            if spec.diagnostics
            else None
        )
        if diagnostics is not None and diagnostics.new_references:
            # A change that refers to something that is not there cannot pass, so the contracts, the mutation runs
            # and the duplicate search are not paid for: the provider is told what to fix and tries again.
            record = read_record(store.path)
            early = decide(
                [
                    gate_provider(record),
                    gate_tree(record, cap.tree_hash),
                    gate_reference_integrity(diagnostics),
                ],
                cap.tree_hash,
                run_id,
                exceptions,
                owner,
            )
            record_review_inputs(store, number, verdict=early, changes=changes)
            return early
        if spec.probe is not None:
            try:
                probed = run_probe(
                    workspace.path, spec.probe, cap.tree_hash, image=spec.check_image
                )
            finally:
                # The app ran in a copy of the tree; whatever it left here is not part of the captured tree.
                restore(workspace, cap.commit)
            store.append("probe", probed)
        contracts, parse_gaps = _contracts(spec, workspace, cap)
        report = check_contracts(changes, contracts, lambda rel: _show(workspace, cap.commit, rel))
        report.gaps = [*parse_gaps, *report.gaps]
        report.gaps.extend(
            _unproven_test_gaps(
                contracts, report, workspace, spec.check_image, spec.check_backend, spec.wsl_distro
            )
        )
        extra_gaps: list[Gap] = []
        for contract in contracts.values():
            if contract.properties and contract.function in report.checked:
                props = run_properties(
                    workspace.path,
                    cap.tree_hash,
                    contract,
                    isolated=True,
                    check_image=spec.check_image,
                    check_backend=spec.check_backend,
                    wsl_distro=spec.wsl_distro,
                )
                for payload in props.checks:
                    store.append("check", payload)
                extra_gaps += props.gaps
                # Hypothesis leaves .hypothesis/ behind; the next capture must not see it.
                restore(workspace, cap.commit)
        effectiveness = _effectiveness(
            contracts, report, workspace.path, spec.check_image, spec.check_backend, spec.wsl_distro
        )
        duplicates: DuplicateReport | None = None
        if registry is not None:
            if registry.indexed_commit() != workspace.base_commit:
                # The registry file is shared: another run rebuilt it from its own repository or commit while this
                # one worked. Search this run's base, not whatever was indexed last.
                registry.refresh(target_repo, workspace.base_commit)
            duplicates = check_duplicates(
                registry,
                changes,
                run_id,
                spec.justifications,
                overrides,
                owner,
                expected_commit=workspace.base_commit,
            )
        record = read_record(store.path)
        checks_gate = gate_checks(record)
        if not spec.checks and checks_gate.state != "fail":
            # Nobody named a verification for this task (a generated property test is not one): a run with no check
            # cannot be more than unverified. It is its own gate, outside what the agent can fix, so the task stops
            # as unverified at once instead of spending its attempts, and the owner can still waive it.
            checks_gate = Gate(
                "named_check",
                "unverified",
                "no check was named for this task; a generated property test is not a named verification",
                True,
            )
        gates = [
            gate_provider(record),
            gate_tree(record, cap.tree_hash),
            gate_ignored(record),
            gate_change(record),
            checks_gate,
            gate_check_isolation(record),
            gate_claims(record),
            gate_analysis(changes),
            *[
                g
                for g in (gate_reference_integrity(diagnostics), gate_diagnostics(diagnostics))
                if g
            ],
            gate_duplicates(duplicates),
            gate_effectiveness(effectiveness),
        ]
        if spec.require_contracts:
            gates.append(gate_contracts(report, extra_gaps))
        egress_gate = gate_egress(record)
        if egress_gate is not None:
            gates.append(egress_gate)
        probe_gate = gate_probe(record)
        if probe_gate is not None:
            gates.append(probe_gate)
        gates.append(gate_evidence(record))
        verdict = decide(gates, cap.tree_hash, run_id, exceptions, owner)
        record_review_inputs(
            store,
            number,
            verdict=verdict,
            duplicates=duplicates,
            contracts=report,
            effectiveness=effectiveness,
            changes=changes,
        )
        return verdict

    with keep_full_logs(LogArtifacts(store)):
        result = run_task(
            adapter,
            policy
            or WorkspacePolicy(
                workspace.path,
                protected_names=getattr(adapter, "protected_names", DEFAULT_PROTECTED_NAMES),
            ),
            workspace,
            spec.request + contract_instructions(spec),
            spec.budget,
            evaluate,
            store=store,
            model=spec.model,
            task_id=run_id,
            prices_per_million=spec.prices_per_million,
            first_context=packet.text if packet is not None else "",
            failure_output=(
                (lambda number: summarizer.describe(failing_output.get(number, [])))
                if summarizer is not None
                else None
            ),
        )
    _require_anchored(store)  # a rewrite after the last append, before anything is promoted
    promoted: str | None = None
    refused: str | None = None
    verdict = result.verdict
    if (
        promote_on_pass
        and result.stop == "passed"
        and result.over_budget is None
        and verdict is not None
    ):
        try:
            promoted = promote(workspace, result.attempts[-1].capture, verdict.promotion_request())
        except PromotionRefused as exc:
            # The paid run is done and recorded. Raising here would hide the run id, the head and the review.
            refused = str(exc)
    if promoted is not None and verdict is not None:
        # Written as the owner's promote writes it, so a later `promote RUN` sees this run was already promoted.
        try:
            record_promotion(
                store,
                outcome=verdict.outcome,
                tree_hash=verdict.tree_hash,
                commit=promoted,
                attempt=result.attempts[-1].number,
                waived={name: (exceptions or {})[name] for name in verdict.waived},
            )
        except EvidenceTampered as exc:  # the branch has moved: say so, not "nothing was promoted"
            raise RecordRewrittenAfterPromotion(str(exc), promoted) from exc
    try:
        _require_anchored(store)
    except EvidenceTampered as exc:
        if promoted is None:
            raise
        raise RecordRewrittenAfterPromotion(str(exc), promoted) from exc
    record = read_record(store.path)
    # The head returned is the one this run wrote, held in memory, not whatever the file ends with now.
    return SessionResult(
        run_id,
        result,
        store.path,
        store.written_head or record.chain.head,
        build_view(record),
        workspace,
        promoted,
        refused,
    )


def standalone_statement() -> dict[str, Any]:
    """What this entry point needs and what it does not, for `capabilities`."""
    return {
        "requires": ["git", "a provider adapter"],
        "does_not_require": [
            "Dream Command",
            "the agent and skill catalog",
            "any Claude hook",
            "a Dream Studio authority database",
        ],
    }
