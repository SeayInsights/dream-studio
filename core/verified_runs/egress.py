"""Scoped network egress for a provider run: a sidecar proxy, an internal network, and the trace that lands in evidence.

THE BOUNDARY. A provider container on Docker's default bridge can reach anything the host can. With an
``EgressPolicy`` it is instead attached to a Docker network created ``--internal`` (no route out of it, no published
ports) and the only other thing on that network is a sidecar container running ``ds-rs egress``
(rust/ds-native/src/egress.rs). The provider is told the proxy through ``HTTP_PROXY``/``HTTPS_PROXY``; a process that
ignores them has nowhere to send a packet. The sidecar is also attached to the default bridge, so the proxy is the one
thing that reaches out, and it reaches only the listed hosts and ports and never a loopback, private or link-local
address (checked on the address it connects to). ``verify_boundary`` (used by the container start) re-reads from Docker
that the network is internal and that the provider has no other network, so the guarantee is checked, not assumed.

THE TRACE. The proxy writes one JSON line per attempt, allowed or refused (method, host, port, path without its query,
status, bytes, reason). ``record_egress`` keeps the lines beside the record and puts their hash in it; ``gate_egress``
fails the run on any refused attempt, because a provider that tried to reach a host outside its scope is not a run
whose result can be trusted to have stayed inside it. WHAT IT DOES NOT SHOW, and says so: HTTPS is a blind tunnel (the
trace has the host, the port and the bytes each way, never the content), and no header value or query string is written
so that a token does not become evidence. It is an account of where the provider connected, not a capture of the wire.

DEFAULT OFF. Nothing here runs unless the caller passes a policy. The sidecar image is built from
``Dockerfile.egress`` on first use (it compiles ``ds-rs`` from the repository's ``rust/`` folder), so a checkout
without ``rust/`` cannot use it and says why.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import subprocess
import tarfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.verified_runs.evidence import EvidenceStore, RunRecord
from core.verified_runs.protected_checks import IsolationUnavailable, _docker

SIDECAR_IMAGE = "dream-studio/egress-sidecar:v1"
_RECIPE_LABEL = "org.dream-studio.egress-recipe-sha256"
_ID = re.compile(r"^[a-f0-9]{12,64}$")
_IMAGE_ID = re.compile(r"^sha256:[a-f0-9]{64}$")
_PATTERN = re.compile(r"^(\*\.)?[A-Za-z0-9]([A-Za-z0-9.:-]*[A-Za-z0-9])?$")
_TRACE_PATH = "/tmp/egress-trace.jsonl"
_MAX_TRACE = 8 * 1024 * 1024
_MAX_DENIED_LISTED = 50
_START_WAIT_S = 30.0
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class EgressPolicy:
    """What a provider run may reach. ``allow`` is a list of hosts (``example.com``, ``*.example.com``, an address)."""

    allow: tuple[str, ...]
    ports: tuple[int, ...] = (80, 443)
    #: Let the proxy reach private addresses. Off. A test that needs a local origin turns it on; a real run must not.
    allow_private: bool = False

    def __post_init__(self) -> None:
        if not self.allow:
            raise ValueError("an egress policy needs at least one allowed host")
        for host in self.allow:
            if not isinstance(host, str) or not _PATTERN.fullmatch(host):
                raise ValueError(f"{host!r} is not an allowed host pattern")
        for port in self.ports:
            if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
                raise ValueError(f"{port!r} is not a port")
        if not self.ports:
            raise ValueError("an egress policy needs at least one port")


def parse_trace(text: str) -> list[dict[str, Any]]:
    """The attempts a trace holds; a line that is not a JSON object is kept as ``{"unreadable": line}``."""
    entries: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            obj = None
        entries.append(obj if isinstance(obj, dict) else {"unreadable": line[:200]})
    return entries


def refused(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The attempts the proxy did not allow. A line that cannot be read is not shown to have been allowed."""
    return [e for e in entries if e.get("allowed") is not True]


def _cp_out(container: str, path: str) -> bytes | None:
    """One file out of a container as bytes, or None when the container has no such file."""
    try:
        done = subprocess.run(
            ["docker", "cp", f"{container}:{path}", "-"], capture_output=True, timeout=60
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise IsolationUnavailable(f"the egress trace could not be read: {exc}") from exc
    if done.returncode:
        return None
    try:
        with tarfile.open(fileobj=io.BytesIO(done.stdout), mode="r:") as archive:
            for member in archive:
                if member.isfile():
                    if member.size > _MAX_TRACE:
                        raise IsolationUnavailable("the egress trace exceeded the size limit")
                    stream = archive.extractfile(member)
                    return stream.read() if stream else None
    except (tarfile.TarError, OSError) as exc:
        raise IsolationUnavailable(f"the egress trace is not readable: {exc}") from exc
    return None


def ensure_egress_image(image: str = SIDECAR_IMAGE) -> str:
    """The immutable id of the sidecar image, building it from ``Dockerfile.egress`` and ``rust/`` when needed."""
    recipe = Path(__file__).with_name("Dockerfile.egress")
    try:
        text = recipe.read_text(encoding="utf-8")
    except OSError as exc:
        raise IsolationUnavailable(f"the egress sidecar recipe could not be read: {exc}") from exc
    recipe_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    reusable = False
    try:
        labels = json.loads(
            _docker("image", "inspect", "--format", "{{json .Config.Labels}}", image).stdout
        )
        reusable = isinstance(labels, dict) and labels.get(_RECIPE_LABEL) == recipe_hash
    except (IsolationUnavailable, TypeError, ValueError):
        pass
    if not reusable:
        source = Path(__file__).resolve().parents[2] / "rust"
        if not (source / "Cargo.toml").is_file():
            raise IsolationUnavailable(
                "the egress sidecar image is not built and this installation has no rust/ folder to build it from"
            )
        try:
            built = subprocess.run(
                ["docker", "build", "--label", f"{_RECIPE_LABEL}={recipe_hash}", "-t", image]
                + ["-f", "-", str(source)],
                input=text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3600,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise IsolationUnavailable(f"egress sidecar image build failed: {exc}") from exc
        if built.returncode:
            raise IsolationUnavailable(
                "egress sidecar image build failed: " + (built.stderr or built.stdout)[-500:]
            )
    image_id = _docker("image", "inspect", "--format", "{{.Id}}", image).stdout.strip()
    if not _IMAGE_ID.fullmatch(image_id):
        raise IsolationUnavailable("Docker returned an invalid sidecar image identifier")
    return image_id


def verify_boundary(container: str, network: str) -> None:
    """Raise unless ``container`` is attached to ``network`` and nothing else, and ``network`` is internal."""
    try:
        attached = json.loads(
            _docker("inspect", "--format", "{{json .NetworkSettings.Networks}}", container).stdout
        )
        internal = _docker("network", "inspect", "--format", "{{.Internal}}", network).stdout
    except (TypeError, ValueError) as exc:
        raise IsolationUnavailable("Docker did not report the provider's network") from exc
    if (
        not isinstance(attached, dict)
        or set(attached) != {network}
        or internal.strip().lower() != "true"
    ):
        raise IsolationUnavailable(
            "Docker did not confine the provider to the internal egress network"
        )


class EgressSidecar:
    """A running ``ds-rs egress`` on an internal Docker network. ``start`` then ``finish``; ``finish`` returns the trace."""

    def __init__(self, policy: EgressPolicy, image: str = SIDECAR_IMAGE):
        self.policy = policy
        self.image = image
        self.network = ""
        self.container = ""
        self.name = ""
        self.process: subprocess.Popen[str] | None = None
        self.port: int | None = None

    def proxy_env(self) -> dict[str, str]:
        """The environment that points a process at the proxy and at nothing that would bypass it."""
        url = f"http://{self.name}:{self.port}"
        return {
            "HTTP_PROXY": url,
            "HTTPS_PROXY": url,
            "http_proxy": url,
            "https_proxy": url,
            "NO_PROXY": "",
            "no_proxy": "",
        }

    def start(self) -> None:
        image_id = ensure_egress_image(self.image)
        suffix = uuid.uuid4().hex[:12]
        self.name = f"ds-egress-{suffix}"
        try:
            _docker(
                "network",
                "create",
                "--internal",
                "--driver",
                "bridge",
                "--label",
                "org.dream-studio.egress=1",
                self.name,
            )
            self.network = self.name
            if (
                _docker("network", "inspect", "--format", "{{.Internal}}", self.network)
                .stdout.strip()
                .lower()
                != "true"
            ):
                raise IsolationUnavailable("Docker did not create the egress network as internal")
            argv = ["egress", "--bind", "0.0.0.0", "--trace", _TRACE_PATH]
            for host in self.policy.allow:
                argv += ["--allow", host]
            for port in self.policy.ports:
                argv += ["--port", str(port)]
            if self.policy.allow_private:
                argv.append("--allow-private")
            self.container = _docker(
                "create",
                "--log-driver",
                "none",
                "--interactive",
                "--name",
                self.name,
                "--network",
                self.network,
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--pids-limit",
                "128",
                "--memory",
                "256m",
                "--user",
                "65534:65534",
                image_id,
                *argv,
                timeout=60,
            ).stdout.strip()
            if not _ID.fullmatch(self.container):
                raise IsolationUnavailable("Docker returned an invalid sidecar identifier")
            # The only route out of the internal network is this one, and only the proxy uses it.
            _docker("network", "connect", "bridge", self.container)
            self.process = subprocess.Popen(
                ["docker", "start", "--attach", "--interactive", self.container],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            self.port = self._read_port()
        except (OSError, IsolationUnavailable):
            self.finish(raise_on_cleanup=False)
            raise

    def _read_port(self) -> int:
        assert self.process is not None and self.process.stdout is not None
        box: list[str] = []
        reader = threading.Thread(
            target=lambda: box.append(self.process.stdout.readline()),  # type: ignore[union-attr]
            daemon=True,
        )
        reader.start()
        reader.join(_START_WAIT_S)
        try:
            port = json.loads(box[0])["port"] if box and box[0].strip() else None
        except (ValueError, KeyError, TypeError):
            port = None
        if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
            raise IsolationUnavailable("the egress proxy did not report a port")
        return port

    def finish(self, raise_on_cleanup: bool = True) -> str:
        """Stop the proxy, read its trace, remove the sidecar and the network. The provider container must be gone."""
        trace = ""
        failures: list[str] = []
        proc = self.process
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()  # the proxy stops when its input closes
                proc.wait(timeout=15)
            except (OSError, subprocess.TimeoutExpired):
                proc.kill()
            for stream in (proc.stdout, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except OSError:
                    pass
            self.process = None
        if self.container and _ID.fullmatch(self.container):
            try:
                raw = _cp_out(self.container, _TRACE_PATH)
                trace = raw.decode("utf-8", errors="replace") if raw else ""
            except IsolationUnavailable as exc:
                failures.append(f"trace: {exc}")
            try:
                _docker("rm", "--force", self.container)
                self.container = ""
            except IsolationUnavailable as exc:
                _LOG.warning("egress sidecar cleanup failed: %s", exc)
                failures.append("sidecar")
        if self.network:
            try:
                _docker("network", "rm", self.network)
                self.network = ""
            except IsolationUnavailable as exc:
                _LOG.warning("egress network cleanup failed: %s", exc)
                failures.append("network")
        if failures and raise_on_cleanup:
            raise IsolationUnavailable(
                "egress cleanup could not be confirmed: " + ", ".join(failures)
            )
        return trace


# ---- the record ------------------------------------------------------------------------------------------------------


def record_egress(
    store: EvidenceStore, attempt: int, policy: EgressPolicy, trace: str
) -> dict[str, Any]:
    """Keep the attempt's trace beside the record and put its hash, counts and every refused attempt in it."""
    name = f"egress-trace-{attempt}.jsonl"
    data = "".join(line + "\n" for line in trace.splitlines() if line.strip()).encode("utf-8")
    target = store.path.with_name(name)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    entries = parse_trace(data.decode("utf-8"))
    bad = refused(entries)
    return store.append(
        "egress",
        {
            "attempt": attempt,
            "allow": list(policy.allow),
            "ports": list(policy.ports),
            "file": name,
            "sha256": hashlib.sha256(data).hexdigest(),
            "attempts": len(entries),
            "refused": len(bad),
            "refused_listed": [
                (
                    {k: e.get(k) for k in ("kind", "host", "port", "method", "path", "reason")}
                    if "unreadable" not in e
                    else e
                )
                for e in bad[:_MAX_DENIED_LISTED]
            ],
        },
    )


def egress_requested(record: RunRecord) -> bool:
    return any(p.get("egress_allow") for p in record.payloads("request"))


def egress_problem(record: RunRecord) -> tuple[str, str] | None:
    """(state, reason) when the egress evidence is missing, altered or shows a refused attempt; None when it is clean."""
    attempts = len(record.payloads("event_log"))
    kept = record.payloads("egress")
    seen = {p.get("attempt") for p in kept}
    missing = [n for n in range(1, attempts + 1) if n not in seen]
    if missing:
        return "fail", "no egress trace was recorded for attempt(s) " + ", ".join(map(str, missing))
    for entry in kept:
        target = record.path.with_name(str(entry.get("file")))
        if not target.is_file():
            return "fail", f"the egress trace {entry.get('file')} is missing"
        if hashlib.sha256(target.read_bytes()).hexdigest() != entry.get("sha256"):
            return "fail", f"the egress trace {entry.get('file')} is not the one the record hashed"
    bad = [e for p in kept for e in p.get("refused_listed", [])]
    count = sum(int(p.get("refused") or 0) for p in kept)
    if count:
        first = bad[0] if bad else {}
        where = (
            f"{first.get('host')}:{first.get('port')}"
            if first.get("host")
            else "an unreadable line"
        )
        return (
            "fail",
            f"the provider tried to reach outside its scope {count} time(s), first {where}: {first.get('reason')}",
        )
    return None
