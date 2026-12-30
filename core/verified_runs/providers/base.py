"""The contract every provider adapter implements, and the default policy that mediates a run's tool calls.

An adapter starts a provider inside a workspace, normalizes what the provider emits into ``ProviderEvent`` records,
puts the provider's permission requests to Dream Studio's policy (never to a provider-side hook), and reports usage as
the provider reported it. Nothing here names a CLI: an API-model adapter that has no process and no flags implements
the same contract (``test_contract_is_provider_neutral`` runs a scripted adapter that has neither).

WHAT AN EVENT IS. Every raw line a provider prints is kept, in order, in the run's raw log; an event is the adapter's
reading of one line and carries the line's index, so nothing the provider said is lost by normalizing it. A line the
adapter cannot classify becomes an ``unclassified`` event, never an error and never dropped.

MEDIATION. A run is mediated when every tool call goes through the policy. The default policy allows reads and edits
inside the workspace and denies everything else, including a tool it has never heard of. A provider path that cannot
be mediated is refused at start by ``mediation_problem`` with a reason that names the provider and the mode.
"""

from __future__ import annotations

import fnmatch
import math
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

# Tools a provider may use under the default policy: they read or write files, and only inside the workspace.
FILE_TOOLS_READ = ("Read", "Glob", "Grep")
FILE_TOOLS_WRITE = ("Edit", "Write", "MultiEdit")
DEFAULT_ALLOWED_TOOLS = FILE_TOOLS_READ + FILE_TOOLS_WRITE

# Input keys that name a path, per tool. A path-taking tool with none of these is checked against the workspace root.
_PATH_KEYS = ("file_path", "path", "notebook_path")
# Keys that can retarget a tool without looking like a path. The third review showed
# cwd, root, url and target pass a check that only looks for "path", "file" and "dir".
_ESCAPE_KEYS = frozenset({"cwd", "root", "url", "target"})
# Names under which a run's own repository lives. A run may not read or write them: writing a git hook or config there
# runs code inside Studio's own capture step, and reading the clone's log names the target checkout. An adapter adds
# the names where its own tool keeps settings (``protected_names`` on the adapter).
DEFAULT_PROTECTED_NAMES = (".git",)
# Tools whose input carries a glob over paths, and the key that holds it. A glob is not a path, so it is checked
# for leaving the workspace rather than resolved. (Grep's own "pattern" is a regular expression, not a glob.)
_GLOB_KEYS = {"Glob": "pattern", "Grep": "glob"}


def _path_like_key(key: str) -> bool:
    lowered = key.lower()
    return any(word in lowered for word in ("path", "file", "dir"))


_BRACES = re.compile(r"\{([^{}]*)\}")
_MAX_EXPANSIONS = 64


def _name_key(part: str) -> str:
    """A path or glob segment as the file system will compare it: Windows drops trailing dots and spaces."""
    return part.lower().rstrip(". ")


_DEVICES = frozenset(
    {"con", "prn", "aux", "nul", "conin$", "conout$"}
    | {f"com{n}" for n in (*range(1, 10), "\u00b9", "\u00b2", "\u00b3")}
    | {f"lpt{n}" for n in (*range(1, 10), "\u00b9", "\u00b2", "\u00b3")}
)
_SHORT_NAME = re.compile(r"~\d")


def _is_device_name(part: str) -> bool:
    """A Windows device name (``CON``, ``nul.txt``, ``COM1``...): not a file in the workspace, whatever follows the dot."""
    return part.lower().split(".", 1)[0].rstrip(" ") in _DEVICES


def _glob_keys(raw: str) -> list[str]:
    """Every way a glob engine could read one segment, for comparing with a protected name.

    The engine may match case-sensitively or not, so the segment is kept as written and also folded (a negated class
    such as ``.gi[!T]`` matches ``.git`` only when case is kept). ``[^x]`` negates in a glob engine, and ``fnmatch``
    reads it as a literal ``^``, so it is also given as ``[!x]``.
    """
    plain = raw.lstrip("!").rstrip(". ")
    out: list[str] = []
    for text in (plain, plain.lower()):
        for form in (text, text.replace("[^", "[!")):
            if form not in out:
                out.append(form)
    return out


def _brace_expansions(segment: str) -> list[str] | None:
    """Every alternative a ``{a,b}`` glob stands for, or None when the pattern is too branchy to expand, which the
    caller must treat as a refusal rather than wave through."""
    out = [segment]
    while True:
        nxt: list[str] = []
        changed = False
        for item in out:
            found = _BRACES.search(item)
            if found is None:
                nxt.append(item)
                continue
            changed = True
            end = found.end()
            for alt in found.group(1).split(","):
                nxt.append(item[: found.start()] + alt + item[end:])
        out = nxt
        if not changed:
            return out
        if len(out) > _MAX_EXPANSIONS:
            return None


def _glob_variants(pattern: str) -> list[str] | None:
    """Every spelling of ``pattern`` the tool could mean, or None when there are too many to reason about.

    Braces are expanded over the WHOLE pattern (an alternative may carry its own slashes or a leading ``/``, ``~``,
    ``$``). A backslash is read both as a separator (Windows) and as an escape (the glob engine), so ``.g\\it`` is
    also ``.git``.
    """
    out: list[str] = []
    for form in {pattern.replace("\\", "/"), pattern.replace("\\", "")}:
        expanded = _brace_expansions(form)
        if expanded is None:
            return None
        out.extend(expanded)
    return out


def _pattern_escapes(pattern: str) -> bool:
    """A glob that names somewhere other than under the workspace. ``..`` anywhere is refused, not only as a whole
    segment, because a brace expansion such as ``{..,x}/*`` builds one."""
    text = pattern.replace("\\", "/")
    return (
        text.startswith(("/", "~", "$", "%")) or (len(text) > 1 and text[1] == ":") or ".." in text
    )


@dataclass(frozen=True)
class ProviderEvent:
    """One normalized event. ``raw_index`` is the position of the line it was read from in the raw log."""

    kind: str
    data: dict[str, Any]
    raw_index: int | None = None


@dataclass(frozen=True)
class Decision:
    allow: bool
    reason: str
    decided_by: str = "studio_policy"


@dataclass(frozen=True)
class Usage:
    """What the provider reported for a run. A figure it did not report is None, never zero."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_creation_tokens: int | None = None
    reported_cost_usd: float | None = None
    cost_basis: str | None = None
    models: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """A figure that cannot be a quantity spent (negative, NaN, infinite, not a number) is a figure not reported.

        The provider writes these numbers. Left as they came, a negative one lowers a running total and a NaN makes
        every comparison with a cap false, so the cap stops holding; as "not reported" they stop the task instead.
        """
        for name in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens"):
            value = getattr(self, name)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 0
            ):
                object.__setattr__(self, name, None)
        cost = self.reported_cost_usd
        if cost is not None:
            try:
                ok = not isinstance(cost, bool) and isinstance(cost, (int, float))
                number = float(cost) if ok else math.nan
            except OverflowError:  # an integer too large for a float
                number = math.nan
            object.__setattr__(
                self,
                "reported_cost_usd",
                number if math.isfinite(number) and number >= 0 else None,
            )


@dataclass(frozen=True)
class RunSpec:
    prompt: str
    workspace: Path
    model: str | None = None
    timeout_s: float = 600.0
    # Arguments the caller wants added to the provider command. A bypass flag in here makes the run unmediated.
    extra_args: tuple[str, ...] = ()
    #: The id the harness gave this launched run; the provider process gets it as ``DS_RUN_ID``, so
    #: every authority write it causes names it (core.verified_runs.run_id).
    run_id: str | None = None


@dataclass
class RunOutcome:
    """How a provider run ended, with everything it emitted."""

    stop_reason: str  # completed | provider_error | timeout | stopped | process_failed | unmediated | protocol_error
    detail: str = ""
    events: list[ProviderEvent] = field(default_factory=list)
    raw_lines: list[str] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    exit_code: int | None = None
    final_text: str = ""
    provider_version: str | None = None
    model: str | None = None
    permission_mode: str | None = None
    tools_exposed: tuple[str, ...] | None = None
    env_names_passed: tuple[str, ...] = ()
    command: tuple[str, ...] = ()
    isolation: str = "uncontained"
    #: The egress policy the run was held to and the proxy's trace of it (None: the run had no egress policy).
    egress_policy: Any = None
    egress_trace: str | None = None


class Policy(Protocol):
    def decide(self, tool: str, tool_input: dict[str, Any]) -> Decision: ...


class WorkspacePolicy:
    """The default policy: reads and edits inside the workspace are allowed, everything else is denied.

    A tool the policy does not know is denied. A path is resolved before it is compared, so ``..`` and a symlink
    leading out of the workspace do not pass. The run's own repository (and any names the adapter adds) are not task
    content and are denied too, as is an input key that looks like a path but is not one the policy checks.
    """

    def __init__(
        self,
        workspace: Path,
        allowed_tools: Sequence[str] = DEFAULT_ALLOWED_TOOLS,
        protected_names: Sequence[str] = DEFAULT_PROTECTED_NAMES,
        windows: bool | None = None,
    ):
        self.workspace = Path(workspace).resolve()
        self.allowed_tools = tuple(allowed_tools)
        self.protected_names = frozenset(name.lower() for name in protected_names)
        # Windows device names, NTFS streams and 8.3 aliases are Windows file-system behaviour: they are denied on
        # Windows, where they would reach run-control state or a device, and are ordinary names elsewhere. Tests
        # pass the platform, so one machine can check both.
        self.windows = os.name == "nt" if windows is None else windows

    def decide(self, tool: str, tool_input: dict[str, Any]) -> Decision:
        if tool not in self.allowed_tools:
            return Decision(False, f"{tool} is not available to a Studio-managed run")
        for key, value in tool_input.items():
            if key in _ESCAPE_KEYS:
                return Decision(
                    False,
                    f"{tool}: {key} can point a tool outside the workspace and is not checked",
                )
            if key not in _PATH_KEYS and _path_like_key(key):
                return Decision(False, f"{tool}: {key} names a path the policy does not check")
            if _GLOB_KEYS.get(tool) == key:
                variants = _glob_variants(value) if isinstance(value, str) else None
                if variants is None or any(_pattern_escapes(v) for v in variants):
                    return Decision(False, f"{tool}: {key} reaches outside the workspace")
                if self._glob_names_protected(variants):
                    return Decision(
                        False,
                        f"{tool}: {key} could match run-control state (.git or the tool's settings); "
                        "name the folder or the extension (for example src/**/*.py) instead",
                    )
        for key in _PATH_KEYS:
            value = tool_input.get(key)
            if value is None:
                continue
            if not isinstance(value, str) or not value:
                return Decision(False, f"{tool}: {key} is not a path")
            if not self._inside(value):
                return Decision(False, f"{tool}: {value} is outside the workspace")
            if self._protected(value):
                return Decision(False, f"{tool}: {value} is run-control state, not task content")
        return Decision(True, f"{tool} inside the workspace")

    def _glob_names_protected(self, variants: Sequence[str]) -> bool:
        """A glob segment that is, or could match, one of the protected names, in any spelling of the pattern.

        A segment made only of ``*`` is not examined: refusing every ``*`` would refuse every search. That broad case
        (``**/*``) is open and listed as such in ``docs/verified-runs/verification-status.md``. A segment this policy
        cannot reason about (extended-glob groups, POSIX classes, an unbalanced brace) is refused.
        """
        for variant in variants:
            for raw in variant.split("/"):
                keys = _glob_keys(raw)
                if not keys[0].strip("*"):
                    continue
                if any(mark in key for key in keys for mark in ("(", ")", "[:", "{", "}")):
                    return True
                if self.windows and any(":" in key or _SHORT_NAME.search(key) for key in keys):
                    # An NTFS stream (``.git::$INDEX_ALLOCATION``) or an 8.3 alias (``GIT~1``) names the same folder.
                    return True
                for name in self.protected_names:
                    if any(key == name or fnmatch.fnmatchcase(name, key) for key in keys):
                        return True
        return False

    def _protected(self, raw: str) -> bool:
        """A path through the run's own repository or settings (or an NTFS stream name)."""
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = self.workspace / candidate
        try:
            resolved = candidate.resolve()
            parts = resolved.relative_to(self.workspace).parts
        except (OSError, ValueError):
            return True
        return any(
            _name_key(part) in self.protected_names
            or ":" in part
            or (self.windows and _is_device_name(part))
            for part in parts
        )

    def _inside(self, raw: str) -> bool:
        if raw.startswith("~"):
            # The tool expands a leading "~" to the home folder; resolving it here as a folder named "~" under the
            # workspace would call an outside path inside.
            return False
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = self.workspace / candidate
        try:
            resolved: Path | None = candidate.resolve()
        except (OSError, ValueError):
            resolved = None
        if resolved is None:
            # A path the OS cannot resolve (for example one with a NUL byte) is never inside the workspace.
            return False
        return resolved == self.workspace or self.workspace in resolved.parents


class ProviderAdapter(Protocol):
    name: str

    def matrix(self) -> dict[str, str]:
        """Per action class: observed, controlled, neither or unverified, as the capability map records."""

    def mediation_problem(self, spec: RunSpec) -> str | None:
        """None when the run can be mediated; otherwise the reason it is refused, naming provider and mode."""

    def run(
        self,
        spec: RunSpec,
        policy: Policy,
        on_event: Callable[[ProviderEvent], None] | None = None,
        stop_check: Callable[[ProviderEvent], str | None] | None = None,
    ) -> RunOutcome:
        """Run the provider to the end of its turn. ``stop_check`` may return a reason to end the run early."""


def run_mediated(
    adapter: ProviderAdapter,
    spec: RunSpec,
    policy: Policy,
    on_event: Callable[[ProviderEvent], None] | None = None,
    stop_check: Callable[[ProviderEvent], str | None] | None = None,
) -> RunOutcome:
    """Run a provider, refusing first if its path cannot be mediated. The one door a Studio-managed run goes through."""
    problem = adapter.mediation_problem(spec)
    if problem:
        return RunOutcome(stop_reason="unmediated", detail=problem)
    return adapter.run(spec, policy, on_event=on_event, stop_check=stop_check)


#: Set in every provider process Studio starts. The owner commands (approve, promote) refuse when it is present.
PROVIDER_ENV = "DS_VERIFIED_RUN_PROVIDER"


def build_env(allowed_names: Sequence[str], extra: dict[str, str] | None = None) -> dict[str, str]:
    """An allow-listed environment for a provider process: only the names given, never the caller's whole one."""
    env = {name: os.environ[name] for name in allowed_names if name in os.environ}
    if extra:
        env.update(extra)
    return env
