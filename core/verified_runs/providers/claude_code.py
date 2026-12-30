"""The Claude Code adapter: one headless ``claude -p`` process over stream-json, mediated by Dream Studio's policy.

Wire format, from the recorded 2.1.330 sessions in Dream Command's ``src-tauri/tests/fixtures/claude`` (read
2026-12-20) and its ADR 0018: the CLI prints one JSON object per line (``system`` ``init``, ``assistant``, ``user``,
``stream_event``, ``control_request``, ``result``); a permission request is a ``control_request`` whose ``request``
has ``subtype: can_use_tool``, a ``tool_name`` and an ``input``, answered by a ``control_response`` carrying
``behavior`` ``allow`` (with ``updatedInput``) or ``deny`` (with a ``message``).

MEDIATION, and why it does not depend on a provider hook. The command asks the CLI to put every permission decision to
this host (``--permission-prompt-tool stdio``), exposes only the file tools (``--tools``), loads no MCP servers and no
slash commands. The CLI's own ``init`` line then reports the permission mode, the tools and the MCP servers the session
really has, and this adapter checks that report: any tool outside the allowed set, any MCP server, or a permission mode
other than ``default`` ends the run as ``unmediated`` before the provider can act. That is the provider's account of
itself, so it is also a stated limit: it shows the configuration the CLI says it applied, not what a defect in the CLI
would do. Settings files the owner or the repository carries are not read through any hook of this adapter's.

The managed default runs the whole CLI in WSL bubblewrap on Windows and in a
disposable Docker filesystem elsewhere. Explicit test executables retain the
legacy host process path for protocol fixtures only.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import PurePosixPath
from typing import Any

from core.verified_runs.egress import EgressPolicy, EgressSidecar
from core.verified_runs.proc import kill_tree
from core.verified_runs.protected_checks import IsolationUnavailable
from core.verified_runs.provider_container import (
    DEFAULT_PROVIDER_IMAGE,
    ProviderContainer,
)
from core.verified_runs.providers.base import (
    DEFAULT_ALLOWED_TOOLS,
    PROVIDER_ENV,
    Decision,
    Policy,
    ProviderEvent,
    RunOutcome,
    RunSpec,
    Usage,
    build_env,
)
from core.verified_runs.run_id import RUN_ID_ENV
from core.verified_runs.runtime_defaults import DEFAULT_ISOLATION_BACKEND
from core.verified_runs.wsl_sandbox import WslProviderSandbox

# A bypass flag makes a run unmediated. Matched against the caller's extra arguments.
_FORBIDDEN_FLAGS = (
    "--dangerously-skip-permissions",
    "--allow-dangerously-skip-permissions",
    "--permission-mode",
    "--permission-prompt-tool",
    "--allowedTools",
    "--allowed-tools",
    "--tools",
    "--settings",
    "--mcp-config",
    "--plugin-dir",
    "--plugin-url",
    "--add-dir",
    "--bare",
)

# Names the provider process may inherit. Auth needs the home folder and, for an API key, the key; the CLAUDE* variables
# a parent Claude Code session sets change the child's behavior (Dream Command ADR 0016), so only the config folder is
# kept of that family.
ENV_ALLOW = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "SystemRoot",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "TMPDIR",
    "HOME",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "LANG",
    "LC_ALL",
    "TERM",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CONFIG_DIR",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "NODE_EXTRA_CA_CERTS",
)
_CONTAINER_ENV = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "SSL_CERT_FILE",
    "NODE_EXTRA_CA_CERTS",
)

_MAX_FIELD = 2000
_STDERR_TAIL = 3500
_MAX_STDOUT_LINE = 256 * 1024
_MAX_STDOUT_CHARS = 4 * 1024 * 1024
_MAX_STDOUT_LINES = 10_000
_STDOUT_QUEUE_LINES = 16
_EXIT_WAIT_S = 10.0
# What a line that is not JSON parses to, so the reader can tell it from any value the provider could have sent.
_UNREADABLE = object()


class _ContainerPathPolicy:
    """Judge container absolute paths against the corresponding run clone path."""

    def __init__(self, policy: Policy, workspace):
        self.policy = policy
        self.workspace = workspace

    def decide(self, tool: str, tool_input: dict[str, Any]) -> Decision:
        translated = dict(tool_input)
        for key in ("file_path", "path", "notebook_path"):
            raw = translated.get(key)
            if isinstance(raw, str) and (raw == "/workspace" or raw.startswith("/workspace/")):
                relative = PurePosixPath(raw).relative_to("/workspace")
                translated[key] = str(self.workspace.joinpath(*relative.parts))
        return self.policy.decide(tool, translated)


def _bounded(value: Any, limit: int = _MAX_FIELD) -> Any:
    """Strings cut to ``limit`` characters with the original length kept; containers cut the same way, recursively."""
    if isinstance(value, str):
        return value if len(value) <= limit else f"{value[:limit]}...[{len(value)} chars]"
    if isinstance(value, dict):
        return {k: _bounded(v, limit) for k, v in value.items()}
    if isinstance(value, list):
        return [_bounded(v, limit) for v in value[:50]]
    return value


def _usage_of(result: dict[str, Any]) -> Usage:
    usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
    model_usage = result.get("modelUsage") if isinstance(result.get("modelUsage"), dict) else {}
    basis = next(
        (
            m.get("costBasis")
            for m in model_usage.values()
            if isinstance(m, dict) and m.get("costBasis")
        ),
        None,
    )

    def num(key: str) -> int | None:
        value = usage.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    cost = result.get("total_cost_usd")
    return Usage(
        input_tokens=num("input_tokens"),
        output_tokens=num("output_tokens"),
        cache_read_tokens=num("cache_read_input_tokens"),
        cache_creation_tokens=num("cache_creation_input_tokens"),
        reported_cost_usd=cost,  # Usage drops a figure that is not a quantity spent
        cost_basis=basis,
        models=tuple(sorted(model_usage)),
    )


def _content_of(obj: dict[str, Any]) -> Any:
    """The ``content`` of a line's ``message``, or None when the message is not an object."""
    message = obj.get("message")
    return message.get("content") if isinstance(message, dict) else None


def _tool_names(raw: Any) -> tuple[str, ...] | None:
    """The tool names an ``init`` line lists, whether it lists names or objects with a name; None when absent."""
    if not isinstance(raw, list):
        return None
    names: list[str] = []
    for item in raw:
        if isinstance(item, str):
            names.append(item)
        elif isinstance(item, dict) and isinstance(item.get("name"), str):
            names.append(item["name"])
        else:
            return None
    return tuple(names)


class ClaudeCodeAdapter:
    name = "claude_code"
    # Where this tool keeps its settings. The clone is the run's own, but a settings file the tool loads is not task
    # content, so a mediated run may not write (or read) it.
    protected_names = (".git", ".claude")

    def __init__(
        self,
        executable: Sequence[str] = ("claude",),
        allowed_tools: Sequence[str] = DEFAULT_ALLOWED_TOOLS,
        container_image: str = DEFAULT_PROVIDER_IMAGE,
        host_fixture: bool = False,
        isolation_backend: str = DEFAULT_ISOLATION_BACKEND,
        wsl_distro: str = "Ubuntu",
        egress: EgressPolicy | None = None,
    ):
        if isolation_backend not in ("docker", "wsl"):
            raise ValueError(f"unsupported provider isolation backend: {isolation_backend}")
        #: Hold the provider's network to this policy (an internal network and a proxy sidecar). Docker runs only.
        self.egress = egress
        self.executable = tuple(executable)
        self.allowed_tools = tuple(allowed_tools)
        self.container_image = container_image
        self._fixture_process = host_fixture
        self.isolation_backend = isolation_backend
        self.wsl_distro = wsl_distro

    def matrix(self) -> dict[str, str]:
        """Per action class, as docs/verified-runs/provider-capability-map.md records it."""
        if self.isolation_backend == "wsl":
            return {
                "file_write_in_workspace": "observed_and_controlled",
                "file_write_outside_workspace": "blocked_by_wsl_bwrap_for_managed_default",
                "shell_command": "denied_by_tool_set",
                "network_call_by_provider_process": "wsl_network_egress_not_yet_restricted",
                "approval": "controlled",
                "settings_or_hooks_change_by_provider": "wsl_sandbox_private_only",
                "token_usage": "reported_by_provider",
            }
        return {
            "file_write_in_workspace": "observed_and_controlled",
            "file_write_outside_workspace": "blocked_by_container_for_managed_default",
            "shell_command": "denied_by_tool_set",
            "network_call_by_provider_process": (
                "allowlist_proxy_on_internal_network"
                if self.egress is not None
                else "docker_bridge_egress_not_yet_restricted"
            ),
            "approval": "controlled",
            "settings_or_hooks_change_by_provider": "container_private_only",
            "token_usage": "reported_by_provider",
        }

    def build_command(self, spec: RunSpec) -> list[str]:
        cmd = [
            *self.executable,
            "-p",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--permission-prompt-tool",
            "stdio",
            "--no-session-persistence",
            "--tools",
            ",".join(self.allowed_tools),
            "--strict-mcp-config",
            "--disable-slash-commands",
        ]
        if spec.model:
            cmd += ["--model", spec.model]
        return cmd + list(spec.extra_args)

    def mediation_problem(self, spec: RunSpec) -> str | None:
        for arg in spec.extra_args:
            for flag in _FORBIDDEN_FLAGS:
                if arg == flag or arg.startswith(flag + "="):
                    return (
                        f"claude_code in stream-json mode cannot be mediated with {flag}: "
                        "it changes who decides which tool runs"
                    )
        if not spec.workspace.is_dir():
            return f"claude_code: the workspace {spec.workspace} is not a folder"
        if self.egress is not None and (
            self._fixture_process or self.isolation_backend != "docker"
        ):
            return (
                "claude_code: an egress policy is enforced only for the Docker provider container, "
                "and this run would not be held to it"
            )
        return None

    def _init_problem(self, init: dict[str, Any]) -> str | None:
        mode = init.get("permissionMode")
        if mode != "default":
            return f"claude_code reported permission mode {mode!r}, not 'default': tool calls may not reach the host"
        tools = _tool_names(init.get("tools"))
        if tools is None:
            return "claude_code did not report its tool set, so mediation cannot be confirmed"
        extra = sorted(set(tools) - set(self.allowed_tools))
        if extra:
            return f"claude_code exposes tools outside the allowed set: {', '.join(extra)}"
        servers = init.get("mcp_servers")
        if servers:
            return "claude_code loaded MCP servers, whose tools are not mediated by this policy"
        return None

    def run(
        self,
        spec: RunSpec,
        policy: Policy,
        on_event: Callable[[ProviderEvent], None] | None = None,
        stop_check: Callable[[ProviderEvent], str | None] | None = None,
    ) -> RunOutcome:
        """One provider turn. With an egress policy the run is wrapped in its sidecar: started first, stopped last."""
        if self.egress is None or self.mediation_problem(spec):
            return self._run(spec, policy, on_event, stop_check, None)
        sidecar = EgressSidecar(self.egress)
        try:
            sidecar.start()
        except (OSError, IsolationUnavailable) as exc:
            return RunOutcome(
                stop_reason="process_failed",
                command=tuple(self.build_command(spec)),
                detail=f"the egress sidecar could not be started: {exc}",
            )
        trace: str | None = None
        cleanup: str | None = None
        try:
            outcome = self._run(spec, policy, on_event, stop_check, sidecar)
        finally:
            # After the provider container has been removed: the network cannot go while it is on it.
            try:
                trace = sidecar.finish()
            except IsolationUnavailable as exc:
                cleanup = str(exc)
        outcome.egress_policy, outcome.egress_trace = self.egress, trace
        if cleanup is not None and outcome.stop_reason == "completed":
            outcome.stop_reason, outcome.detail = "process_failed", cleanup
        return outcome

    def _run(
        self,
        spec: RunSpec,
        policy: Policy,
        on_event: Callable[[ProviderEvent], None] | None,
        stop_check: Callable[[ProviderEvent], str | None] | None,
        sidecar: EgressSidecar | None,
    ) -> RunOutcome:
        problem = self.mediation_problem(spec)
        command = tuple(self.build_command(spec))
        env = build_env(
            ENV_ALLOW if self._fixture_process else _CONTAINER_ENV,
            {PROVIDER_ENV: "1", **({RUN_ID_ENV: spec.run_id} if spec.run_id else {})},
        )
        if sidecar is not None:
            # Over the host's own proxy variables, which a provider on the internal network must not keep.
            env.update(sidecar.proxy_env())
        outcome = RunOutcome(
            stop_reason="process_failed", command=command, env_names_passed=tuple(sorted(env))
        )
        if problem:
            outcome.stop_reason, outcome.detail = "unmediated", problem
            return outcome

        container: ProviderContainer | WslProviderSandbox | None = None
        try:
            if self._fixture_process:
                popen_kwargs: dict[str, Any] = {}
                if os.name == "nt":
                    popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
                else:
                    popen_kwargs["start_new_session"] = True
                proc = subprocess.Popen(
                    list(command),
                    cwd=str(spec.workspace),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=env,
                    **popen_kwargs,
                )
            else:
                container = (
                    WslProviderSandbox(spec.workspace, command, env, self.wsl_distro)
                    if self.isolation_backend == "wsl"
                    else ProviderContainer(
                        spec.workspace,
                        self.container_image,
                        command,
                        env,
                        **({"network": sidecar.network} if sidecar is not None else {}),
                    )
                )
                proc = container.start()
                outcome.isolation = (
                    "wsl-bwrap-workspace-only"
                    if self.isolation_backend == "wsl"
                    else "docker-no-mount"
                )
        except (OSError, IsolationUnavailable) as exc:
            if container is not None:
                container.finish(import_files=False)
            outcome.detail = f"could not start {command[0]}: {exc}"
            return outcome

        if container is not None:
            policy = _ContainerPathPolicy(policy, spec.workspace)

        lines: queue.Queue[str | None] = queue.Queue(maxsize=_STDOUT_QUEUE_LINES)
        consumer_done = threading.Event()
        output_overflow = threading.Event()
        overflow_reason = ""
        stderr_tail: list[str] = []

        def mark_overflow(reason: str) -> None:
            nonlocal overflow_reason
            if not overflow_reason:
                overflow_reason = reason
            output_overflow.set()

        def offer(line: str | None) -> None:
            while not consumer_done.is_set():
                try:
                    lines.put(line, timeout=0.1)
                    return
                except queue.Full:
                    continue

        def pump_stdout() -> None:
            assert proc.stdout is not None
            while line := proc.stdout.readline(_MAX_STDOUT_LINE + 1):
                if len(line) > _MAX_STDOUT_LINE or (
                    len(line) == _MAX_STDOUT_LINE and not line.endswith("\n")
                ):
                    mark_overflow("provider output exceeded the per-line limit")
                    break
                offer(line.rstrip("\r\n"))
            offer(None)

        def pump_stderr() -> None:
            # Keep reading after the budget so a blocked stderr pipe cannot stall
            # the process before stdout delivers its result. Only the tail is kept.
            assert proc.stderr is not None
            seen = 0
            while chunk := proc.stderr.readline(4096):
                seen += len(chunk)
                stderr_tail[:] = [("".join(stderr_tail) + chunk)[-_STDERR_TAIL:]]
                if seen > _MAX_STDOUT_CHARS:
                    mark_overflow("provider output exceeded the capture limit")

        pumps = [
            threading.Thread(target=pump_stdout, daemon=True),
            threading.Thread(target=pump_stderr, daemon=True),
        ]
        for pump in pumps:
            pump.start()

        def emit(kind: str, data: dict[str, Any], raw_index: int | None) -> ProviderEvent:
            event = ProviderEvent(kind, data, raw_index)
            outcome.events.append(event)
            if on_event:
                on_event(event)
            return event

        def send(obj: dict[str, Any]) -> bool:
            assert proc.stdin is not None
            with contextlib.suppress(
                OSError, ValueError
            ):  # a closed pipe is reported to the caller as False
                proc.stdin.write(json.dumps(obj) + "\n")
                proc.stdin.flush()
                return True
            return False

        deadline = time.monotonic() + spec.timeout_s
        sent = send({"type": "user", "message": {"role": "user", "content": spec.prompt}})
        stop: str | None = None if sent else "process_failed"
        if not sent:
            outcome.detail = "the provider process closed its input before the task was sent"
        ended = False
        aborted = False
        stdout_chars = 0
        try:
            while stop is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    stop = "timeout"
                    outcome.detail = f"no end of turn within {spec.timeout_s:g} seconds"
                    break
                if output_overflow.is_set():
                    stop = "process_failed"
                    outcome.detail = overflow_reason or "provider output exceeded the capture limit"
                    break
                try:
                    line = lines.get(timeout=min(0.25, remaining))
                except queue.Empty:
                    continue
                if line is None:
                    stop = "process_failed"
                    outcome.detail = (
                        "provider output exceeded the per-line limit"
                        if output_overflow.is_set()
                        else "the provider process closed its output before the end of the turn"
                    )
                    break
                if not line.strip():
                    continue
                stdout_chars += len(line)
                if stdout_chars > _MAX_STDOUT_CHARS or len(outcome.raw_lines) >= _MAX_STDOUT_LINES:
                    stop = "process_failed"
                    outcome.detail = "provider output exceeded the capture limit"
                    break
                outcome.raw_lines.append(line)
                index = len(outcome.raw_lines) - 1
                reason = self._handle_line(line, index, outcome, policy, emit, send, stop_check)
                if reason == "turn_ended":
                    ended = True
                    break
                if reason is not None:
                    stop = reason
        except BaseException:
            aborted = True
            raise
        finally:
            consumer_done.set()
            if stop is not None or not ended:
                kill_tree(proc)
            else:
                with contextlib.suppress(
                    OSError
                ):  # the process has ended its turn; its input is no longer needed
                    proc.stdin.close()  # type: ignore[union-attr]
                try:
                    proc.wait(timeout=_EXIT_WAIT_S)
                except subprocess.TimeoutExpired:
                    kill_tree(proc)
            try:
                outcome.exit_code = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                outcome.exit_code = None
            for pump in pumps:
                pump.join(timeout=2)
            if ended and output_overflow.is_set():
                stop = "process_failed"
                outcome.detail = overflow_reason or "provider output exceeded the per-line limit"
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                with contextlib.suppress(
                    OSError, ValueError, AttributeError
                ):  # cleanup after the process is gone
                    stream.close()  # type: ignore[union-attr]
            if aborted and container is not None:
                container.finish(import_files=False)

        if stop is not None:
            outcome.stop_reason = stop
        if stop in ("process_failed", "timeout") and stderr_tail:
            outcome.detail = (
                outcome.detail + " | stderr: " + "".join(stderr_tail)[-_STDERR_TAIL:]
            ).strip(" |")
        if container is not None:
            try:
                if outcome.stop_reason == "completed" and outcome.exit_code != 0:
                    outcome.stop_reason = "process_failed"
                    outcome.detail = f"provider container exited with {outcome.exit_code}"
                container.finish(import_files=outcome.stop_reason == "completed")
            except IsolationUnavailable as exc:
                outcome.stop_reason = "process_failed"
                outcome.detail = f"provider output could not be admitted: {exc}"
        return outcome

    def _handle_line(
        self,
        line: str,
        index: int,
        outcome: RunOutcome,
        policy: Policy,
        emit: Callable[[str, dict[str, Any], int | None], ProviderEvent],
        send: Callable[[dict[str, Any]], bool],
        stop_check: Callable[[ProviderEvent], str | None] | None,
    ) -> str | None:
        """Read one line. Returns None to go on, ``turn_ended`` at the result, or a stop reason."""
        try:
            obj: Any = json.loads(line)
        except (ValueError, RecursionError):
            # Not JSON, a number past the integer-digit limit, or nested past the parser's depth: all unreadable.
            obj = _UNREADABLE
        if obj is _UNREADABLE:
            emit("unreadable", {"line": _bounded(line, 300)}, index)
            return None
        if not isinstance(obj, dict):
            emit("unclassified", {"json_type": type(obj).__name__}, index)
            return None
        kind = obj.get("type")
        event: ProviderEvent | None = None

        if kind == "system" and obj.get("subtype") == "init":
            outcome.provider_version = obj.get("claude_code_version")
            outcome.model = obj.get("model")
            outcome.permission_mode = obj.get("permissionMode")
            tools = _tool_names(obj.get("tools"))
            outcome.tools_exposed = tools
            event = emit(
                "session_started",
                {
                    "model": obj.get("model"),
                    "version": obj.get("claude_code_version"),
                    "permission_mode": obj.get("permissionMode"),
                    "tools": list(tools) if tools is not None else None,
                    "mcp_servers": _bounded(obj.get("mcp_servers")),
                    "session_id": obj.get("session_id"),
                },
                index,
            )
            problem = self._init_problem(obj)
            if problem:
                outcome.detail = problem
                return "unmediated"
        elif kind == "assistant":
            content = _content_of(obj)
            for block in content if isinstance(content, list) else []:
                event = None
                btype = block.get("type") if isinstance(block, dict) else None
                if btype == "text":
                    outcome.final_text = block.get("text", "")
                    event = emit("text", {"text": _bounded(block.get("text", ""), 4000)}, index)
                elif btype == "tool_use":
                    event = emit(
                        "tool_use",
                        {
                            "id": block.get("id"),
                            "name": block.get("name"),
                            "input": _bounded(block.get("input")),
                        },
                        index,
                    )
                elif btype == "thinking":
                    event = emit("thinking", {"chars": len(block.get("thinking") or "")}, index)
                if event is not None and stop_check is not None:
                    # Each block is judged on its own: a line that carries three tool calls is three calls to the cap.
                    reason = stop_check(event)
                    if reason:
                        return reason
            event = None
        elif kind == "user":
            content = _content_of(obj)
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    event = emit(
                        "tool_result",
                        {
                            "tool_use_id": block.get("tool_use_id"),
                            "is_error": bool(block.get("is_error")),
                            "content": _bounded(block.get("content")),
                        },
                        index,
                    )
        elif kind == "control_request":
            event = self._handle_control_request(obj, index, policy, emit, send)
        elif kind == "control_cancel_request":
            event = emit("approval_withdrawn", {"request_id": obj.get("request_id")}, index)
        elif kind == "result":
            outcome.usage = _usage_of(obj)
            ok = obj.get("subtype") == "success" and not obj.get("is_error")
            event = emit(
                "turn_ended",
                {
                    "ok": ok,
                    "subtype": obj.get("subtype"),
                    "terminal_reason": obj.get("terminal_reason"),
                    "num_turns": obj.get("num_turns"),
                    "permission_denials": _bounded(obj.get("permission_denials")),
                },
                index,
            )
            if outcome.permission_mode is None or outcome.tools_exposed is None:
                # The init line is where the provider reports who decides and what it can do. A turn that ended without
                # one was never shown to be mediated, so it is not counted as a mediated run.
                outcome.stop_reason = "unmediated"
                outcome.detail = (
                    "the provider never reported its configuration; mediation was not confirmed"
                )
            elif not ok:
                outcome.stop_reason = "provider_error"
                outcome.detail = _bounded(
                    str(obj.get("result") or obj.get("subtype") or "the turn failed"), 500
                )
            else:
                outcome.stop_reason = "completed"
                if isinstance(obj.get("result"), str):
                    outcome.final_text = obj["result"]
            return "turn_ended"
        elif kind in ("stream_event", "rate_limit_event") or (
            kind == "system" and obj.get("subtype") != "init"
        ):
            return None  # kept in the raw log; not an event of its own
        else:
            event = emit("unclassified", {"type": kind}, index)

        if event is not None and stop_check is not None:
            return stop_check(event)
        return None

    def _handle_control_request(
        self,
        obj: dict[str, Any],
        index: int,
        policy: Policy,
        emit: Callable[[str, dict[str, Any], int | None], ProviderEvent],
        send: Callable[[dict[str, Any]], bool],
    ) -> ProviderEvent:
        request_id = obj.get("request_id")
        request = obj.get("request") if isinstance(obj.get("request"), dict) else {}
        subtype = request.get("subtype")
        if not isinstance(request_id, str) or not request_id:
            return emit(
                "approval_unanswerable", {"why": "a request with no id cannot be answered"}, index
            )
        if (
            subtype != "can_use_tool"
            or not isinstance(request.get("tool_name"), str)
            or not request["tool_name"]
        ):
            # A request this host does not handle still waits for an answer; refuse it by name.
            send(
                {
                    "type": "control_response",
                    "response": {
                        "subtype": "error",
                        "request_id": request_id,
                        "error": f"this host does not handle {subtype!r}",
                    },
                }
            )
            return emit(
                "approval_requested",
                {"request_id": request_id, "subtype": subtype, "handled": False},
                index,
            )
        tool = request["tool_name"]
        tool_input = request.get("input") if isinstance(request.get("input"), dict) else {}
        emit(
            "approval_requested",
            {"request_id": request_id, "tool": tool, "input": _bounded(tool_input)},
            index,
        )
        try:
            decision = policy.decide(tool, tool_input)
        except Exception as exc:  # an error in the policy is a denial, never an allow
            decision = Decision(False, f"the policy failed: {type(exc).__name__}")
        if decision.allow:
            answer: dict[str, Any] = {"behavior": "allow", "updatedInput": tool_input}
        else:
            answer = {"behavior": "deny", "message": decision.reason}
        send(
            {
                "type": "control_response",
                "response": {"subtype": "success", "request_id": request_id, "response": answer},
            }
        )
        return emit(
            "approval_answered",
            {
                "request_id": request_id,
                "tool": tool,
                "allow": decision.allow,
                "reason": decision.reason,
                "decided_by": decision.decided_by,
            },
            index,
        )
