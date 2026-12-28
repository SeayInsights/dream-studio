"""An ephemeral live probe of a web or API change: start the app in a throwaway worker, send planned requests, judge them.

THE WORKER is the check runtime that already exists (``protected_checks.run_isolated``): a no-network, read-only,
non-root container made from a copy of the captured tree. The target app and ``probe_runner.py`` run inside it together
and talk over its loopback, so the app can reach nothing and nothing can reach it; one container, started for one
probe, removed after. The app's start command comes from the task's spec (the owner's), never from the provider.

WHAT IT CATCHES. A server error (any 5xx) on a planned request, a request that must be refused without credentials
(``requires_auth``) and is answered 2xx, a status outside ``expect_status``, an app that does not come up, a worker that
does not run. WHAT IT DOES NOT, and says so: it sends only the requests the spec lists, so it shows those paths behave,
not that the app has no other hole; it is a smoke probe of named behavior, not a scanner. A probe that could not run
is recorded as a failed probe, never as a pass.
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.verified_runs.evidence import RunRecord
from core.verified_runs.protected_checks import DEFAULT_IMAGE, IsolationUnavailable, run_isolated

_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
# A probe marked requires_auth is sent WITHOUT credentials; one that carries them would not test the boundary.
_CREDENTIAL_HEADERS = frozenset({"authorization", "cookie", "x-api-key", "proxy-authorization"})
_RUNNER = Path(__file__).with_name("probe_runner.py")
_MAX_REPORT = 256 * 1024


@dataclass(frozen=True)
class Probe:
    id: str
    path: str
    method: str = "GET"
    headers: dict[str, str] = field(default_factory=dict)
    body: str | None = None
    #: Sent with no credentials and must be refused: a 2xx is an auth bypass.
    requires_auth: bool = False
    #: When given, the status must be one of these.
    expect_status: tuple[int, ...] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("a probe needs an id")
        if not isinstance(self.path, str) or not self.path.startswith("/") or " " in self.path:
            raise ValueError(f"probe {self.id!r}: path must start with / and hold no space")
        if self.method not in _METHODS:
            raise ValueError(
                f"probe {self.id!r}: method {self.method!r} is not one of {sorted(_METHODS)}"
            )
        if self.requires_auth and any(k.lower() in _CREDENTIAL_HEADERS for k in self.headers):
            raise ValueError(
                f"probe {self.id!r}: requires_auth probes are sent without credentials"
            )
        if self.requires_auth and self.expect_status is not None:
            raise ValueError(f"probe {self.id!r}: requires_auth and expect_status are alternatives")


@dataclass(frozen=True)
class ProbeSpec:
    start: tuple[str, ...]
    port: int
    probes: tuple[Probe, ...]
    ready_timeout_s: float = 20.0
    request_timeout_s: float = 10.0
    timeout_s: float = 180.0

    def __post_init__(self) -> None:
        if not self.start or not all(isinstance(a, str) and a for a in self.start):
            raise ValueError("the probe needs a start command: a non-empty list of strings")
        if (
            isinstance(self.port, bool)
            or not isinstance(self.port, int)
            or not 0 < self.port < 65536
        ):
            raise ValueError(f"{self.port!r} is not a port")
        if not self.probes:
            raise ValueError("the probe needs at least one request")
        ids = [p.id for p in self.probes]
        if len(set(ids)) != len(ids):
            raise ValueError("probe ids must be unique")
        for name in ("ready_timeout_s", "request_timeout_s", "timeout_s"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                raise ValueError(f"{name} must be a positive number")

    @classmethod
    def from_json(cls, data: Any) -> "ProbeSpec":
        if not isinstance(data, dict):
            raise ValueError("the probe spec must be a JSON object")
        probes = []
        for item in data.get("probes") or []:
            if not isinstance(item, dict):
                raise ValueError("each probe must be a JSON object")
            expect = item.get("expect_status")
            probes.append(
                Probe(
                    id=item.get("id"),
                    path=item.get("path"),
                    method=str(item.get("method", "GET")).upper(),
                    headers=dict(item.get("headers") or {}),
                    body=item.get("body"),
                    requires_auth=bool(item.get("requires_auth", False)),
                    expect_status=tuple(expect) if expect is not None else None,
                )
            )
        extra = {
            k: data[k] for k in ("ready_timeout_s", "request_timeout_s", "timeout_s") if k in data
        }
        return cls(tuple(data.get("start") or ()), data.get("port"), tuple(probes), **extra)

    def runner_spec(self) -> dict[str, Any]:
        return {
            "start": list(self.start),
            "port": self.port,
            "ready_timeout_s": self.ready_timeout_s,
            "request_timeout_s": self.request_timeout_s,
            "probes": [
                {
                    "id": p.id,
                    "path": p.path,
                    "method": p.method,
                    "headers": p.headers,
                    "body": p.body,
                }
                for p in self.probes
            ],
        }


def judge(spec: ProbeSpec, report: dict[str, Any]) -> list[str]:
    """Every way the runner's report fails the spec, as sentences. Empty means every planned request behaved."""
    failures: list[str] = []
    if not report.get("ready"):
        tail = str(report.get("app_output_tail") or "").strip()[-300:]
        failures.append(
            f"the app did not start listening on port {spec.port} (exit {report.get('app_exit')})"
            + (f": {tail}" if tail else "")
        )
        return failures
    results = {r.get("id"): r for r in report.get("results") or [] if isinstance(r, dict)}
    for probe in spec.probes:
        result = results.get(probe.id)
        status = result.get("status") if result else None
        label = f"{probe.method} {probe.path} ({probe.id})"
        if result is None:
            failures.append(f"{label}: no result was reported")
        elif isinstance(status, bool) or not isinstance(status, int):
            failures.append(f"{label}: no response ({result.get('error')})")
        elif status >= 500:
            failures.append(f"{label}: server error {status}")
        elif probe.requires_auth and 200 <= status < 300:
            failures.append(f"{label}: auth bypass, answered {status} with no credentials")
        elif probe.expect_status is not None and status not in probe.expect_status:
            failures.append(
                f"{label}: answered {status}, expected one of {list(probe.expect_status)}"
            )
    return failures


def _parse(output: str) -> dict[str, Any] | None:
    for line in reversed(output.splitlines()):
        if line.startswith("{"):
            try:
                found = json.loads(line)
            except ValueError:
                return None
            return found if isinstance(found, dict) else None
    return None


def run_probe(
    source: Path, spec: ProbeSpec, tree_hash: str, *, image: str = DEFAULT_IMAGE
) -> dict[str, Any]:
    """Run the probe against the captured tree in ``source`` and return the evidence payload."""
    base: dict[str, Any] = {
        "tree_hash": tree_hash,
        "port": spec.port,
        "start": list(spec.start),
        "isolation": "docker-no-network",
    }
    with tempfile.TemporaryDirectory(prefix="studio-probe-") as temp:
        runner = Path(temp) / "probe_runner.py"
        runner.write_bytes(_RUNNER.read_bytes())
        plan = Path(temp) / "probe_spec.json"
        plan.write_text(json.dumps(spec.runner_spec()), encoding="utf-8")
        try:
            ran = run_isolated(
                source,
                [
                    "python",
                    "/workspace/.studio_probe_runner.py",
                    "/workspace/.studio_probe_spec.json",
                ],
                image=image,
                timeout_s=spec.timeout_s,
                extra_files={
                    runner: "/workspace/.studio_probe_runner.py",
                    plan: "/workspace/.studio_probe_spec.json",
                },
                max_output=_MAX_REPORT,
            )
        except IsolationUnavailable as exc:
            return {
                **base,
                "passed": False,
                "ran": False,
                "failures": [f"the probe worker could not run: {exc}"],
            }
    report = None if ran.timed_out else _parse(ran.output_tail)
    if ran.timed_out:
        failures = [f"the probe worker did not finish within {spec.timeout_s:g} seconds"]
    elif ran.exit_code != 0 or report is None:
        failures = [
            f"the probe worker failed (exit {ran.exit_code}): {ran.output_tail.strip()[-300:]}"
        ]
    else:
        failures = judge(spec, report)
    return {
        **base,
        "ran": report is not None,
        "passed": not failures,
        "failures": failures,
        "ready": bool(report and report.get("ready")),
        "results": (report or {}).get("results", []),
        "duration_s": ran.duration_s,
    }


def probe_requested(record: RunRecord) -> bool:
    return any(p.get("probe") for p in record.payloads("request"))


def probe_problem(record: RunRecord) -> tuple[str, str] | None:
    """(state, reason) when the probe evidence for the record's tree is missing or shows a failure; None when clean."""
    mine = [p for p in record.payloads("probe") if p.get("tree_hash") == record.tree_hash]
    if not mine:
        stale = len(record.payloads("probe"))
        extra = f" ({stale} recorded for other trees were not counted)" if stale else ""
        return "fail", "no live probe result was recorded for this tree" + extra
    bad = [p for p in mine if not p.get("passed")]
    if bad:
        first = (bad[-1].get("failures") or ["the probe failed"])[0]
        return "fail", f"the live probe failed: {first}"
    return None
