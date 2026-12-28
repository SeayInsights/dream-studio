"""ds verified-run -- run one task under Dream Studio's own verification, and review what was recorded.

This command does not read the Dream Studio authority database, the agent and skill catalog, Dream Command, or any
Claude hook. It needs git and a provider. Output is a review of the evidence record, and the exit status says whether
the verdict is a pass (0) or not (1); a usage error is 2; `show` and `list` exit 3 for a record that does not verify.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import math
import shlex
import sys
from pathlib import Path
from typing import Any

from core.config.paths import home_dir
from core.verified_runs.runtime_defaults import DEFAULT_ISOLATION_BACKEND

#: Bumped when the shape of `capabilities` or of `--json` output changes incompatibly.
INTERFACE_VERSION = 2

PROVIDERS = {
    "claude": "Claude Code, headless, every tool call mediated by Dream Studio (verified by a real run)",
}
NOT_IMPLEMENTED = {
    "codex": "no adapter yet: see docs/verified-runs/provider-capability-map.md for what was observed",
}


def _whole(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _amount(text: str) -> float:
    """A number above zero that is not NaN or infinite: ``nan`` parses as a float and compares false with every cap."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from None
    if not (math.isfinite(value) and value > 0):
        raise argparse.ArgumentTypeError("must be a finite number above zero")
    return value


def _port(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("port must be a whole number") from None
    if not 1 <= value <= 65535:
        raise argparse.ArgumentTypeError("port must be from 1 through 65535")
    return value


def _loopback_host(text: str) -> str:
    if text.lower() == "localhost":
        return text
    try:
        local = ipaddress.ip_address(text).is_loopback
    except ValueError:
        local = False
    if not local:
        raise argparse.ArgumentTypeError("the run API may listen only on a loopback address")
    return text


def register(subcommands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    cmd = subcommands.add_parser(
        "verified-run",
        help="Run a task in its own clone under Studio's verification and review the evidence",
    )
    cmd.add_argument(
        "--interface-version",
        type=int,
        default=INTERFACE_VERSION,
        help="Major JSON interface version required by this caller",
    )
    sub = cmd.add_subparsers(dest="verified_run_command", required=True)
    sub.add_parser("capabilities", help="What this interface provides and does not need (JSON)")
    serve = sub.add_parser("serve", help="Serve the authenticated local HTTP run API")
    serve.add_argument("--host", type=_loopback_host, default="127.0.0.1")
    serve.add_argument("--port", type=_port, default=8774)

    start = sub.add_parser("start", help="Run one task and print its review")
    start.add_argument("--repo", required=True, help="The git checkout the task is for")
    start.add_argument("--request", required=True, help="What the provider is asked to do")
    start.add_argument("--branch", help="Target branch (default: the checkout's current branch)")
    start.add_argument("--provider", required=True, help="claude (codex is not implemented)")
    start.add_argument(
        "--provider-isolation",
        choices=("docker", "wsl"),
        default=DEFAULT_ISOLATION_BACKEND,
        help="Contained provider runtime (WSL requires Linux provider installation)",
    )
    start.add_argument("--wsl-distro", default="Ubuntu", help="WSL distro for the wsl runtime")
    start.add_argument(
        "--check-isolation",
        choices=("docker", "wsl"),
        default=DEFAULT_ISOLATION_BACKEND,
        help="Contained runtime for named and generated checks",
    )
    start.add_argument("--model", required=True, help="Provider model name or alias")
    start.add_argument(
        "--check-image",
        default=None,
        help="Local Docker image with the target project's test dependencies",
    )
    start.add_argument(
        "--check",
        action="append",
        default=[],
        metavar="ID=COMMAND",
        help="A verification command run on the resulting tree, e.g. unit=pytest tests/test_x.py "
        "(POSIX quoting; use forward slashes in paths). Repeatable. With none, the run is unverified.",
    )
    start.add_argument(
        "--criterion",
        action="append",
        default=[],
        help="An acceptance criterion to record. Repeatable; at least one is required (refused by start, as JSON "
        "under --json, rather than by the parser)",
    )
    start.add_argument("--max-attempts", type=_whole, default=3)
    start.add_argument("--max-tokens", type=_whole)
    start.add_argument(
        "--max-usd", type=_amount, help="Cap on the provider's estimated (list-price) spend"
    )
    start.add_argument("--max-tool-calls", type=_whole, help="Cap per attempt")
    start.add_argument("--attempt-timeout", type=_amount, default=600.0)
    start.add_argument("--max-wall", type=_amount, help="Cap on the whole task, in seconds")
    start.add_argument(
        "--context",
        action="append",
        default=[],
        metavar="PATH::SYMBOL",
        help="A function the task is about, e.g. core/handles.py::slugify_handle. The first prompt then carries its "
        "source, what it calls, what calls it and its tests, cut to a size cap (needs the optional ds-rs binary; "
        "without it the prompt is unchanged). Repeatable.",
    )
    start.add_argument(
        "--local-model",
        metavar="NAME",
        help="Opt in: a model served by Ollama on this machine summarizes what the failing checks printed, and the retry "
        "prompt carries the summary (default off: the prompt carries no check output). Never touches a verdict.",
    )
    start.add_argument(
        "--local-endpoint",
        default=None,
        help="Where that model is served; must be a loopback address (default http://127.0.0.1:11434)",
    )
    start.add_argument(
        "--no-contracts", action="store_true", help="Do not require behavior contracts"
    )
    start.add_argument(
        "--no-diagnostics",
        action="store_true",
        help="Do not run pyright, tsc or cargo check on the base and final trees",
    )
    start.add_argument(
        "--no-duplicate-check",
        action="store_true",
        help="Skip the duplicate search (the run is then unverified)",
    )
    start.add_argument(
        "--egress-allow",
        action="append",
        default=[],
        metavar="HOST",
        help="Hold the provider's network to this host (repeatable; example.com or *.example.com). The "
        "provider runs on an internal Docker network and reaches only these hosts through a proxy "
        "sidecar; an attempt on any other host fails the run. Default: the Docker bridge, unrestricted",
    )
    start.add_argument(
        "--egress-port",
        action="append",
        type=_whole,
        default=[],
        metavar="PORT",
        help="A port the egress proxy may reach (repeatable; default 80 and 443)",
    )
    start.add_argument(
        "--fast-clone",
        action="store_true",
        help="Build the run's clone from a copy-on-write copy of the repository's objects where the "
        "file system supports it (btrfs, XFS, APFS); otherwise the ordinary isolated clone is used",
    )
    start.add_argument(
        "--probe-spec",
        metavar="FILE",
        help="A JSON file naming how to start the app and the requests to send it (see the user guide). The "
        "app runs on the captured tree in a throwaway no-network Docker worker; a 5xx, an auth bypass or an "
        "app that does not come up fails the run",
    )
    start.add_argument(
        "--promote",
        action="store_true",
        help="Move the target branch if the verdict is a pass for this tree",
    )
    start.add_argument(
        "--runs-home", help="Where runs and records are kept (default: <studio home>/verified-runs)"
    )
    start.add_argument("--json", action="store_true", dest="as_json")

    approve = sub.add_parser(
        "approve",
        help="Owner: waive one waivable gate of a recorded run (no gate named: list what can be waived)",
    )
    approve.add_argument("run_id")
    approve.add_argument("--gate", help="The gate to waive for this run and tree")
    approve.add_argument(
        "--yes", action="store_true", help="The owner's explicit yes, without a prompt"
    )
    promote_cmd = sub.add_parser(
        "promote",
        help="Owner: move the target branch to a recorded run's result, if the verdict allows it",
    )
    promote_cmd.add_argument("run_id")
    promote_cmd.add_argument(
        "--yes", action="store_true", help="The owner's explicit yes, without a prompt"
    )
    marker = sub.add_parser("marker", help="Is a directory a Studio-managed run workspace?")
    marker.add_argument("path")
    marker.add_argument("--json", action="store_true", dest="as_json")
    for owner_cmd in (approve, promote_cmd):
        owner_cmd.add_argument("--runs-home")
        owner_cmd.add_argument("--json", action="store_true", dest="as_json")
        owner_cmd.add_argument(
            "--anchor",
            help="The head hash printed when the run finished, to detect a rewritten record",
        )

    for name, text in (("list", "List recorded runs"), ("show", "Review one recorded run")):
        item = sub.add_parser(name, help=text)
        item.add_argument("--runs-home")
        item.add_argument("--json", action="store_true", dest="as_json")
        if name == "show":
            item.add_argument("run_id")
            item.add_argument(
                "--cursor",
                type=int,
                default=0,
                help="Read evidence entries starting at this zero-based cursor",
            )
            item.add_argument(
                "--limit",
                type=_whole,
                default=100,
                help="Maximum evidence entries returned in JSON (default 100)",
            )
            item.add_argument(
                "--anchor",
                help="The head hash printed when the run finished, to detect a rewritten record",
            )


def runs_home(args: argparse.Namespace, dream_studio_home: Path | None) -> Path:
    if getattr(args, "runs_home", None):
        return Path(args.runs_home)
    return (dream_studio_home or home_dir()) / "verified-runs"


def capabilities() -> dict[str, Any]:
    from core.verified_runs.providers.claude_code import ClaudeCodeAdapter
    from core.verified_runs.review import LIMITS
    from core.verified_runs.session import standalone_statement

    return {
        "interface": "ds verified-run",
        "interface_version": INTERFACE_VERSION,
        "commands": [
            "capabilities",
            "start",
            "list",
            "show",
            "approve",
            "promote",
            "marker",
            "serve",
        ],
        "not_yet_implemented": ["duplicate-override approval (Python API only)"],
        "providers": PROVIDERS,
        "providers_not_implemented": NOT_IMPLEMENTED,
        "provider_isolation_backends": ["docker", "wsl"],
        "check_isolation_backends": ["docker", "wsl"],
        "default_provider_isolation": DEFAULT_ISOLATION_BACKEND,
        "default_check_isolation": DEFAULT_ISOLATION_BACKEND,
        "provider_capabilities": {
            "claude": ClaudeCodeAdapter(isolation_backend=DEFAULT_ISOLATION_BACKEND).matrix(),
            "claude_docker": ClaudeCodeAdapter(isolation_backend="docker").matrix(),
            "claude_wsl": ClaudeCodeAdapter(isolation_backend="wsl").matrix(),
            "codex": {
                "file_write_in_workspace": "unavailable",
                "file_write_outside_workspace": "unavailable",
                "shell_command": "unavailable",
                "network_call_by_provider_process": "unavailable",
                "approval": "unavailable",
                "settings_or_hooks_change_by_provider": "unavailable",
                "token_usage": "unavailable",
            },
        },
        "coverage_gaps": [
            "Codex adapter unavailable; no Codex action is observed or controlled by this interface",
            "Claude process network and provider-side settings or hooks are not completely controlled",
            "A same-user local process can read owner authority; protected feature admission remains closed",
        ],
        "languages_analysed": ["python"],
        "standalone": standalone_statement(),
        "evidence": "hash-chained record; tamper-evident, not immutable; anchor the head hash elsewhere",
        "limits": list(LIMITS),
    }


def _envelope(
    command: str, *, data: Any = None, error: dict[str, str] | None = None
) -> dict[str, Any]:
    return {
        "interface_version": INTERFACE_VERSION,
        "command": command,
        "ok": error is None,
        "data": data if error is None else None,
        "error": error,
    }


def _print_json(command: str, *, data: Any = None, error: dict[str, str] | None = None) -> None:
    print(
        json.dumps(
            _envelope(command, data=data, error=error), indent=2, sort_keys=True, default=list
        )
    )


def _fail(command: str, code: str, message: str, *, as_json: bool, status: int) -> int:
    if as_json:
        _print_json(command, error={"code": code, "message": message})
    else:
        print(message, file=sys.stderr)
    return status


def parse_check(text: str):
    from core.verified_runs.session import check_spec

    check_id, sep, command = text.partition("=")
    if not sep or not check_id.strip() or not command.strip():
        raise ValueError(f"--check needs ID=COMMAND, got {text!r}")
    return check_spec(check_id.strip(), shlex.split(command, posix=True), command.strip())


# A record that does not verify is not a success: a script that runs `show RUN --anchor HEAD && trust` must stop.
# Same codes as approve and promote use for a tampered record (3) and for one Studio did not write (1).
_RECORD_PROBLEM = {
    "tampered": ("evidence_tampered", 3),
    "unreadable": ("record_unreadable", 1),
}


def _severity(code: int) -> int:
    """Tampered outranks unreadable outranks fine, whatever the numbers say."""
    return {0: 0, 1: 1, 3: 2}[code]


def _view_for(record_path: Path, anchor: str | None):
    from core.verified_runs.evidence import read_record
    from core.verified_runs.review import build_view

    return build_view(read_record(record_path, expected_head=anchor))


def _emit(
    view,
    as_json: bool,
    extra: list[str] | None = None,
    *,
    command: str = "show",
    metadata: dict[str, Any] | None = None,
) -> None:
    if as_json:
        _print_json(command, data={"run": view.as_dict(), **(metadata or {})})
        return
    print(view.render())
    for line in extra or []:
        print(line)


def _start(args: argparse.Namespace, home: Path) -> int:
    from core.verified_runs.approvals import OwnerApprovals
    from core.verified_runs.duplicates import Registry
    from core.verified_runs.evidence import EvidenceTampered
    from core.verified_runs.isolation import IsolationError
    from core.verified_runs.providers.claude_code import ClaudeCodeAdapter
    from core.verified_runs.session import TaskSpec, run_verified_task
    from core.verified_runs.task_loop import TaskBudget

    if (
        not args.request.strip()
        or not args.model.strip()
        or not args.criterion
        or not all(criterion.strip() for criterion in args.criterion)
    ):
        return _fail(
            "start",
            "invalid_request",
            "start requires a nonempty request, model, and acceptance criterion",
            as_json=args.as_json,
            status=2,
        )
    if args.provider in NOT_IMPLEMENTED:
        return _fail(
            "start",
            "provider_unavailable",
            f"provider {args.provider!r}: {NOT_IMPLEMENTED[args.provider]}",
            as_json=args.as_json,
            status=2,
        )
    if args.provider not in PROVIDERS:
        return _fail(
            "start",
            "invalid_provider",
            f"unknown provider {args.provider!r}; choose from: {', '.join(PROVIDERS)}",
            as_json=args.as_json,
            status=2,
        )
    try:
        checks = [parse_check(c) for c in args.check]
    except ValueError as exc:
        return _fail("start", "invalid_check", str(exc), as_json=args.as_json, status=2)
    from core.verified_runs.context_packet import ContextTargetError, parse_target

    try:
        context_targets = [parse_target(c) for c in args.context]
    except ContextTargetError as exc:
        return _fail("start", "invalid_context", str(exc), as_json=args.as_json, status=2)
    from core.verified_runs.local_model import DEFAULT_ENDPOINT, LocalModelSettings

    try:
        local_model = LocalModelSettings(
            model=args.local_model or "", endpoint=args.local_endpoint or DEFAULT_ENDPOINT
        )
    except ValueError as exc:
        return _fail("start", "invalid_local_model", str(exc), as_json=args.as_json, status=2)
    if args.local_endpoint and not args.local_model:
        return _fail(
            "start",
            "invalid_local_model",
            "--local-endpoint needs --local-model: the local model is off unless one is named",
            as_json=args.as_json,
            status=2,
        )
    if args.check_isolation == "wsl" and args.check_image:
        return _fail(
            "start",
            "invalid_check_image",
            "a Docker check image cannot be used with WSL checks",
            as_json=args.as_json,
            status=2,
        )
    from core.verified_runs.protected_checks import DEFAULT_IMAGE

    egress = None
    if args.egress_allow or args.egress_port:
        from core.verified_runs.egress import EgressPolicy

        try:
            egress = EgressPolicy(
                allow=tuple(args.egress_allow),
                **({"ports": tuple(args.egress_port)} if args.egress_port else {}),
            )
        except ValueError as exc:
            return _fail("start", "invalid_egress", str(exc), as_json=args.as_json, status=2)
        if args.provider_isolation != "docker":
            return _fail(
                "start",
                "invalid_egress",
                "an egress policy is enforced only for the Docker provider container "
                "(use --provider-isolation docker)",
                as_json=args.as_json,
                status=2,
            )

    probe = None
    if args.probe_spec:
        from core.verified_runs.probe import ProbeSpec

        try:
            probe = ProbeSpec.from_json(
                json.loads(Path(args.probe_spec).read_text(encoding="utf-8"))
            )
        except (OSError, ValueError) as exc:
            return _fail(
                "start",
                "invalid_probe",
                f"the probe spec {args.probe_spec} is not usable: {exc}",
                as_json=args.as_json,
                status=2,
            )
        if args.check_isolation != "docker":
            return _fail(
                "start",
                "invalid_probe",
                "the live probe runs in a Docker worker (use --check-isolation docker)",
                as_json=args.as_json,
                status=2,
            )

    spec = TaskSpec(
        request=args.request,
        criteria=list(args.criterion),
        checks=checks,
        budget=TaskBudget(
            max_attempts=args.max_attempts,
            max_tokens=args.max_tokens,
            max_estimated_usd=args.max_usd,
            max_tool_calls_per_attempt=args.max_tool_calls,
            attempt_timeout_s=args.attempt_timeout,
            max_wall_s=args.max_wall,
        ),
        model=args.model,
        check_image=args.check_image or DEFAULT_IMAGE,
        check_backend=args.check_isolation,
        wsl_distro=args.wsl_distro,
        target_branch=args.branch,
        require_contracts=not args.no_contracts,
        context_targets=context_targets,
        fast_clone=args.fast_clone,
        diagnostics=not args.no_diagnostics,
        probe=probe,
        local_model=local_model,
    )
    try:
        result = run_verified_task(
            Path(args.repo),
            home,
            spec,
            ClaudeCodeAdapter(
                isolation_backend=args.provider_isolation,
                wsl_distro=args.wsl_distro,
                egress=egress,
            ),
            registry=None if args.no_duplicate_check else Registry(home / "registry.db"),
            owner=OwnerApprovals(home),
            promote_on_pass=args.promote,
        )
    except IsolationError as exc:
        return _fail(
            "start",
            "workspace_unavailable",
            f"the task could not be set up or captured: {exc}",
            as_json=args.as_json,
            status=1,
        )
    except EvidenceTampered as exc:
        promoted = getattr(exc, "promoted", None)
        said = (
            f"the target branch WAS already moved to {promoted}, then the record stopped verifying: {exc}"
            if promoted
            else f"the run was stopped and nothing was promoted: {exc}"
        )
        return _fail(
            "start",
            "evidence_tampered",
            f"{said}\nTreat the record in the run folder as untrusted.",
            as_json=args.as_json,
            status=3,
        )
    note = [
        "",
        f"run: {result.run_id}",
        f"record: {result.record_path}",
        f"workspace: {result.workspace.path}",
        f"head: {result.head}  (keep this somewhere the run folder is not; `show --anchor` checks against it)",
        f"stop: {result.task.stop}: {result.task.reason}",
        *(
            [f"OVER BUDGET: {result.task.over_budget} (not promoted automatically)"]
            if result.task.over_budget
            else []
        ),
        f"promoted: {result.promoted_commit or 'no'}",
        *([f"PROMOTION REFUSED: {result.promotion_refused}"] if result.promotion_refused else []),
    ]
    _emit(
        result.view,
        args.as_json,
        note,
        command="start",
        metadata={
            "run_id": result.run_id,
            "record_path": str(result.record_path),
            "workspace": str(result.workspace.path),
            "head": result.head,
            "stop": result.task.stop,
            "promoted_commit": result.promoted_commit,
            "promotion_refused": result.promotion_refused,
        },
    )
    verdict = result.verdict
    if result.task.over_budget or result.promotion_refused:
        return 1  # a script that runs `start --promote && deploy` must not go on when nothing was promoted
    return 0 if verdict is not None and verdict.outcome == "PASS" else 1


def _marker(args: argparse.Namespace) -> int:
    from core.verified_runs.marker import read_marker

    try:
        reading = read_marker(Path(args.path))
    except NotADirectoryError as exc:
        return _fail("marker", "invalid_path", str(exc), as_json=args.as_json, status=2)
    body = {"status": reading.status, "detail": reading.detail, "marker": reading.marker}
    if args.as_json:
        _print_json("marker", data=body)
    else:
        print(f"{reading.status}: {reading.detail}")
    return 1 if reading.status == "unreadable" else 0


def _confirmed(args: argparse.Namespace, question: str) -> bool:
    """The owner's yes: --yes, or a typed `yes` at a terminal. Anything else, including no terminal, is a no."""
    if args.yes:
        return True
    if not sys.stdin.isatty():
        return False
    return input(f"{question} Type yes to go ahead: ").strip().lower() == "yes"


def _owner(command: str, args: argparse.Namespace, home: Path) -> int:
    from core.verified_runs.evidence import EvidenceTampered
    from core.verified_runs.owner import (
        OwnerActionRefused,
        approve_exception,
        pending_exceptions,
        promote_recorded,
        why_nothing_to_waive,
    )

    try:
        if command == "approve" and not args.gate:
            gates = pending_exceptions(home, args.run_id, args.anchor)
            reasons = why_nothing_to_waive(home, args.run_id, args.anchor) if not gates else []
            if args.as_json:
                _print_json(
                    "approve",
                    data={
                        "run_id": args.run_id,
                        "waivable": [{"gate": g.name, "detail": g.detail} for g in gates],
                        "reasons": reasons,
                    },
                )
            else:
                for gate in gates:
                    print(f"{gate.name}: {gate.detail}")
                if not gates:
                    print("nothing in this run can be waived")
                    for reason in reasons:
                        print(f"  {reason}")
            return 0
        if command == "approve":
            question = f"Waive gate {args.gate!r} for run {args.run_id}?"
            answer = approve_exception(
                home,
                args.run_id,
                args.gate,
                confirmed=_confirmed(args, question),
                anchor=args.anchor,
            )
            if args.as_json:
                _print_json(
                    "approve",
                    data={
                        "run_id": args.run_id,
                        "gate": answer.gate,
                        "created": answer.created,
                        "issued_at": answer.approval.issued_at,
                    },
                )
            else:
                print(
                    f"{'approved' if answer.created else 'already approved'}: {answer.gate} for run {args.run_id}"
                    f" (issued {answer.approval.issued_at})"
                )
            return 0
        question = f"Move the target branch to run {args.run_id}'s result?"
        done = promote_recorded(
            home, args.run_id, confirmed=_confirmed(args, question), anchor=args.anchor
        )
        if args.as_json:
            _print_json(
                "promote",
                data={
                    "run_id": args.run_id,
                    "commit": done.commit,
                    "outcome": done.outcome,
                    "waived": done.waived,
                    "head": done.head,
                },
            )
        else:
            print(
                f"promoted {done.commit} ({done.outcome}; waived: {', '.join(done.waived) or 'none'})"
            )
            print(f"head: {done.head}  (keep this somewhere the run folder is not)")
        return 0
    except OwnerActionRefused as exc:
        return _fail(
            command, "owner_action_refused", f"refused: {exc}", as_json=args.as_json, status=1
        )
    except EvidenceTampered as exc:
        return _fail(
            command,
            "evidence_tampered",
            f"refused: the record does not verify: {exc}",
            as_json=args.as_json,
            status=3,
        )


def _list(home: Path, as_json: bool) -> int:
    rows = []
    status = 0
    for record in sorted((home / "records").glob("*/evidence.jsonl")):
        view = _view_for(record, None)
        problem = _RECORD_PROBLEM.get(view.run_status)
        if problem:
            status = max(status, problem[1], key=_severity)
        verdict = view.sections.get("verdict")
        rows.append(
            {
                "run_id": record.parent.name,
                "record": view.run_status,
                "verdict": verdict["outcome"] if verdict else None,
                "request": view.request[:80],
            }
        )
    bad = [
        f"{row['run_id']} is {row['record']}" for row in rows if row["record"] in _RECORD_PROBLEM
    ]
    if as_json:
        if bad:
            # The same rule as `show`: nothing from a record that does not verify is handed back as a success.
            return _fail(
                "list",
                "records_do_not_verify",
                "records that do not verify: " + "; ".join(bad) + " (show RUN for each)",
                as_json=True,
                status=status,
            )
        _print_json("list", data=rows)
    else:
        for row in rows:
            print(
                f"{row['run_id']}  record {row['record']}  verdict {row['verdict'] or 'not recorded'}  {row['request']}"
            )
        if not rows:
            print("no runs recorded")
    return status


def dispatch(
    args: argparse.Namespace,
    *,
    source_root: Path | None = None,
    dream_studio_home: Path | None = None,
) -> int:
    del source_root  # nothing here reads the Dream Studio authority or its source tree
    command = args.verified_run_command
    if args.interface_version != INTERFACE_VERSION:
        _print_json(
            command,
            error={
                "code": "unsupported_interface_version",
                "message": f"interface version {args.interface_version} is not supported; use {INTERFACE_VERSION}",
            },
        )
        return 2
    if command == "capabilities":
        _print_json("capabilities", data=capabilities())
        return 0
    if command == "serve":
        import uvicorn

        from integrations.mcp.auth import ensure_token
        from integrations.run_api.app import build_app

        ensure_token(dream_studio_home)
        uvicorn.run(build_app(dream_studio_home=dream_studio_home), host=args.host, port=args.port)
        return 0
    if command == "marker":
        return _marker(args)
    home = runs_home(args, dream_studio_home)
    if command in ("approve", "promote"):
        return _owner(command, args, home)
    if command == "start":
        return _start(args, home)
    if command == "list":
        return _list(home, args.as_json)
    record = home / "records" / args.run_id / "evidence.jsonl"
    if not record.is_file():
        return _fail(
            "show",
            "run_not_found",
            f"no record for run {args.run_id!r} under {home}",
            as_json=args.as_json,
            status=2,
        )
    from core.verified_runs.evidence import read_record
    from core.verified_runs.review import build_view

    reading = read_record(record, expected_head=args.anchor)
    if args.cursor < 0 or args.cursor > len(reading.entries) or args.limit > 1000:
        return _fail(
            "show",
            "invalid_cursor",
            "cursor or limit is outside the evidence record",
            as_json=args.as_json,
            status=2,
        )
    next_cursor = min(args.cursor + args.limit, len(reading.entries))
    events = (
        reading.entries[slice(args.cursor, next_cursor)] if reading.status != "tampered" else []
    )
    view = build_view(reading)
    problem = _RECORD_PROBLEM.get(view.run_status)
    if problem and args.as_json:
        # Nothing in a record that does not verify is evidence, so the machine-readable answer carries no run data.
        return _fail("show", problem[0], view.chain, as_json=True, status=problem[1])
    _emit(
        view,
        args.as_json,
        command="show",
        metadata={
            "run_id": args.run_id,
            "events": events,
            "next_cursor": next_cursor if reading.status != "tampered" else None,
        },
    )
    return problem[1] if problem else 0
