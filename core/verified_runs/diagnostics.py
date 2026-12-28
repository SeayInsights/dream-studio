"""Language diagnostics of a run's change, base against final (work order 78881aa0).

``pyright`` (Python), ``tsc`` (TypeScript) and ``cargo check`` (Rust) are run headless on the base tree and on the tree the
run left, and only what the run INTRODUCED is reported: an error the base already had is not the run's. A tool that is
not installed is not run and nothing is said about it, as ``native`` does for ``ds-rs``; this layer adds evidence where
it can and never makes a run unverified for lack of a tool.

TWO KINDS OF NEW ERROR. A reference error (an import that does not resolve, a name that is not defined, a module that has
no such member) means the change refers to something that is not there, and it is checked first so a run is stopped before
the slower checks are paid for. Any other new error is a type error.

WHAT IS RUN WHERE. Each tree is a fresh local clone of the run's workspace at one commit, so the two sides see the same
files and neither sees a leftover of the provider. The tools run on the host with the environment names of the check
runner only. ``tsc`` and ``pyright`` do not run the code they read. ``cargo check`` does (build scripts, procedural macros,
a compiler wrapper in ``.cargo/config.toml``), so it is not run on a tree that has any of those; that is reported as
a tool that could not be used, not as a pass.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

from core.verified_runs.check_runner import ENV_NAMES
from core.verified_runs.isolation import _git_env
from core.verified_runs.proc import run_bounded

TIMEOUT_S = 180.0
MAX_OUTPUT = 8_000_000

#: Codes that mean "the thing referred to is not there". Everything else an error is a type error.
REFERENCE_CODES: dict[str, frozenset[str]] = {
    "pyright": frozenset(
        {"reportMissingImports", "reportUndefinedVariable", "reportAttributeAccessIssue"}
    ),
    "tsc": frozenset(
        {"TS2307", "TS2304", "TS2305", "TS2724", "TS2552", "TS2503", "TS2792", "TS2614"}
    ),
    "cargo": frozenset(
        {"E0432", "E0433", "E0425", "E0412", "E0405", "E0531", "E0532", "E0574", "E0583", "E0423"}
    ),
}
_PY = (".py",)
_TS = (".ts", ".tsx", ".mts", ".cts")
_RS = (".rs",)
_TSC_LINE = re.compile(
    r"^(?P<path>.+?)\((?P<line>\d+),\d+\): error (?P<code>TS\d+): (?P<message>.*)$"
)


@dataclass(frozen=True)
class Diagnostic:
    tool: str
    path: str  # relative to the tree, forward slashes
    line: int
    code: str
    message: str

    @property
    def key(self) -> tuple[str, str, str, str]:
        """What makes two diagnostics the same one: not the line, which moves when code above it is edited."""
        return (self.tool, self.path, self.code, self.message)

    @property
    def is_reference(self) -> bool:
        return self.code in REFERENCE_CODES.get(self.tool, frozenset())

    def __str__(self) -> str:
        return f"{self.path}:{self.line} {self.code} {self.message}"


@dataclass(frozen=True)
class ToolRun:
    tool: str
    status: str  # ok | timeout | unusable
    detail: str = ""
    diagnostics: tuple[Diagnostic, ...] = ()


@dataclass
class DiagnosticsReport:
    ran: list[str] = field(default_factory=list)  # tools that completed on both trees
    new: list[Diagnostic] = field(
        default_factory=list
    )  # errors the final tree has and the base does not
    problems: list[str] = field(
        default_factory=list
    )  # tools that could not give an answer for this change
    skipped: list[str] = field(
        default_factory=list
    )  # tools that could not be used here at all, and why

    @property
    def new_references(self) -> list[Diagnostic]:
        return [d for d in self.new if d.is_reference]

    @property
    def new_type_errors(self) -> list[Diagnostic]:
        return [d for d in self.new if not d.is_reference]

    @property
    def empty(self) -> bool:
        """Nothing ran and nothing went wrong: there is no evidence either way and no gate to report."""
        return not (self.ran or self.problems)


# ---- the tools ---------------------------------------------------------------------------------------------------


def _json_objects(text: str) -> list[dict]:
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                out.append(value)
    return out


def _relative(tree: Path, name: str) -> str:
    path = Path(name)
    try:
        path = path.resolve().relative_to(tree.resolve()) if path.is_absolute() else path
    except ValueError:
        pass
    return str(path).replace("\\", "/")


def parse_pyright(tree: Path, text: str) -> list[Diagnostic] | None:
    start, end = text.find("{"), text.rfind("}")
    try:
        data = json.loads(text[start : end + 1])
        found = data["generalDiagnostics"]
    except (ValueError, KeyError, TypeError):
        return None
    out = []
    for item in found:
        if item.get("severity") != "error":
            continue
        line = (item.get("range") or {}).get("start", {}).get("line", 0) + 1
        out.append(
            Diagnostic(
                "pyright",
                _relative(tree, str(item.get("file", ""))),
                line,
                str(item.get("rule") or "error"),
                str(item.get("message", "")).replace("\r", "").replace("\n", " "),
            )
        )
    return out


def parse_tsc(tree: Path, text: str) -> list[Diagnostic]:
    out = []
    for raw in text.splitlines():
        m = _TSC_LINE.match(raw.strip())
        if m:
            out.append(
                Diagnostic(
                    "tsc",
                    _relative(tree, m["path"]),
                    int(m["line"]),
                    m["code"],
                    m["message"].strip(),
                )
            )
    return out


def parse_cargo(tree: Path, text: str) -> list[Diagnostic]:
    out = []
    for obj in _json_objects(text):
        if obj.get("reason") != "compiler-message":
            continue
        msg = obj.get("message") or {}
        spans = [s for s in msg.get("spans") or [] if s.get("is_primary")]
        if msg.get("level") != "error" or not spans:
            continue  # warnings, and the closing "aborting due to N previous errors"
        out.append(
            Diagnostic(
                "cargo",
                _relative(tree, spans[0].get("file_name", "")),
                int(spans[0].get("line_start") or 0),
                str((msg.get("code") or {}).get("code") or "error"),
                str(msg.get("message", "")),
            )
        )
    return out


def runs_workspace_code(tree: Path) -> str | None:
    """Why ``cargo check`` must not run on this tree, or None. Build scripts, procedural macros and a configured
    wrapper or runner are programs the provider wrote or named."""
    if (tree / ".cargo").exists():
        return "a .cargo directory can name a compiler wrapper"
    for manifest in tree.rglob("Cargo.toml"):
        if any(part in ("target", "node_modules", ".git") for part in manifest.parts):
            continue
        text = manifest.read_text(encoding="utf-8", errors="replace")
        if re.search(r"^\s*build\s*=", text, re.M) or re.search(r"proc-macro\s*=\s*true", text):
            return (
                f"{manifest.relative_to(tree).as_posix()} has a build script or a procedural macro"
            )
        if (manifest.parent / "build.rs").exists():
            return f"{manifest.parent.relative_to(tree).as_posix() or '.'}/build.rs would run"
    return None


@dataclass(frozen=True)
class _Tool:
    name: str
    binary: str
    suffixes: tuple[str, ...]
    needs: str | None  # a file the tree must have for the tool to mean anything
    argv: Callable[[Sequence[str]], list[str]]
    parse: Callable[[Path, str], list[Diagnostic] | None]


TOOLS = (
    _Tool(
        "pyright",
        "pyright",
        _PY,
        None,
        lambda files: ["pyright", "--outputjson", *files],
        parse_pyright,
    ),
    _Tool(
        "tsc",
        "tsc",
        _TS,
        "tsconfig.json",
        lambda files: ["tsc", "--noEmit", "--pretty", "false", "-p", "tsconfig.json"],
        parse_tsc,
    ),
    _Tool(
        "cargo",
        "cargo",
        _RS,
        "Cargo.toml",
        lambda files: ["cargo", "check", "--offline", "--message-format=json", "--quiet"],
        parse_cargo,
    ),
)


def _env() -> dict[str, str]:
    env = {n: os.environ[n] for n in (*ENV_NAMES, "CARGO_HOME", "RUSTUP_HOME") if n in os.environ}
    env.update({"PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1", "CI": "1"})
    return env


def run_tool(
    tool: _Tool, tree: Path, files: Sequence[str], timeout_s: float = TIMEOUT_S
) -> ToolRun:
    """One tool on one tree. It never raises: a tool that cannot answer is a ``ToolRun`` that says so."""
    if tool.name == "cargo" and (why := runs_workspace_code(tree)):
        return ToolRun(tool.name, "unusable", f"not run: {why}")
    argv = tool.argv(files)
    exe = shutil.which(tool.binary)
    if exe is None:
        return ToolRun(tool.name, "unusable", f"{tool.binary} is not installed")
    try:
        ran = run_bounded([exe, *argv[1:]], tree, _env(), timeout_s, max_output=MAX_OUTPUT)
    except OSError as exc:
        return ToolRun(tool.name, "unusable", f"could not be started: {exc}")
    if ran.timed_out:
        return ToolRun(tool.name, "timeout", f"killed after {timeout_s:g} seconds")
    parsed = tool.parse(tree, ran.output_tail)
    if parsed is None or (ran.exit_code != 0 and not parsed):
        # Output nobody can read, or a failing exit with no error in it, is the tool failing, not the code under it.
        return ToolRun(
            tool.name, "unusable", f"exited {ran.exit_code}: {ran.output_tail.strip()[-200:]}"
        )
    return ToolRun(tool.name, "ok", "", tuple(parsed))


# ---- base against final ------------------------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> None:
    done = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_git_env(),
    )
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip() or f"git {' '.join(args)} failed")


def _checkout(workspace: Path, commit: str, dest: Path) -> None:
    _git(
        dest.parent,
        "clone",
        "--local",
        "--no-hardlinks",
        "-q",
        "--no-checkout",
        str(workspace),
        str(dest),
    )
    _git(dest, "checkout", "-q", "--detach", commit)


def new_errors(base: ToolRun, final: ToolRun) -> list[Diagnostic]:
    """Diagnostics of ``final`` beyond those of ``base`` (a multiset: a second copy of a known error is new)."""
    known = Counter(d.key for d in base.diagnostics)
    out = []
    for d in final.diagnostics:
        if known[d.key] > 0:
            known[d.key] -= 1
        else:
            out.append(d)
    return out


def check_diagnostics(
    workspace: Path,
    base_commit: str,
    final_commit: str,
    changed_files: Sequence[str],
    timeout_s: float = TIMEOUT_S,
) -> DiagnosticsReport:
    """Run each installed tool that applies to the changed files on both trees and report what is new."""
    report = DiagnosticsReport()
    applicable = [
        t
        for t in TOOLS
        if any(f.endswith(t.suffixes) for f in changed_files) and shutil.which(t.binary) is not None
    ]
    if not applicable:
        return report
    parent = Path(tempfile.mkdtemp(prefix="studio-diagnostics-"))
    try:
        trees = {"base": parent / "base", "final": parent / "final"}
        try:
            _checkout(Path(workspace), base_commit, trees["base"])
            _checkout(Path(workspace), final_commit, trees["final"])
        except (RuntimeError, OSError) as exc:
            report.problems.append(f"the trees could not be prepared: {exc}")
            return report
        for tool in applicable:
            if tool.needs and not (trees["final"] / tool.needs).is_file():
                report.skipped.append(f"{tool.name}: no {tool.needs}")
                continue
            files = [f for f in changed_files if f.endswith(tool.suffixes)]
            if tool.name == "pyright" and not any((trees["final"] / f).is_file() for f in files):
                continue  # every changed Python file was deleted: nothing to check
            runs = {
                side: run_tool(tool, tree, [f for f in files if (tree / f).is_file()], timeout_s)
                for side, tree in trees.items()
            }
            base, final = runs["base"], runs["final"]
            if base.status == final.status == "unusable":
                report.skipped.append(f"{tool.name}: {final.detail}")
            elif "timeout" in (base.status, final.status):
                report.problems.append(
                    f"{tool.name} did not finish: "
                    + (final.detail if final.status == "timeout" else f"base: {base.detail}")
                )
            elif final.status != "ok":
                report.problems.append(
                    f"{tool.name} could not check the final tree: {final.detail}"
                )
            elif base.status != "ok":
                report.problems.append(
                    f"{tool.name} could not check the base tree, so new errors cannot be told from old: {base.detail}"
                )
            else:
                report.ran.append(tool.name)
                report.new.extend(new_errors(base, final))
    finally:
        shutil.rmtree(parent, ignore_errors=True)
    return report
