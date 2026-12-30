"""What the Rust workflow must do for the kernel crates, read from its structure and not its text.

The kernel dependency policy (``core.gates.kernel_dependencies``) is only as strong as the CI job
that runs it and builds the kernel crates from the lock with the network off. A check that looks
for a line of text in the workflow is satisfied by a commented-out line, an ``echo``, a step
switched off, a command after ``exit``... so this one parses the YAML and the shell:

* the job named in the policy has a step that runs ``cargo fetch --locked``, a step that runs
  ``cargo build --frozen --offline -p <each kernel crate>`` and a step that runs
  ``python -m core.gates.kernel_dependencies``, the fetch before the build;
* each is a line of a ``run`` script that is one simple command and nothing else: no ``&&``,
  ``||``, ``;``, ``|``, trailing ``&`` or redirect around it, not inside a here-document, a function, an ``if``, ``case`` or loop, and not after ``exit``, ``return``,
  ``exec`` or ``set +e``;
* the line has exactly the flags the policy names: any other word (``--help``,
  ``--manifest-path``, ``--workspace``, ``--observed``) is a refusal;
* the step has no ``if``, no ``continue-on-error`` that is not false, no ``shell``, no
  ``timeout-minutes`` that is not positive, and no ``env`` that sets cargo, rustc or Python
  behaviour; the job, and the workflow, the same; cargo steps run in ``rust`` and the policy in
  the repository root;
* the job runs on every runner the shipped targets need, and no matrix ``exclude`` takes one away;
* the workflow still runs on ``push`` and ``pull_request`` with ``paths`` that cover the policy,
  the gate, the sources it reads, the document and the test.

What a script reader cannot see (a function that is defined and called, a ``cd`` before the
build, a command another step undoes) is not claimed: it is listed under ``not_covered`` in the
policy.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

WORKFLOW = Path(".github/workflows/rust.yml")
WORKFLOW_NAME = WORKFLOW.as_posix()
CI_JOB = "ds-store"
RUNNER_FOR_TARGET = {
    "x86_64-unknown-linux-gnu": "ubuntu-latest",
    "aarch64-apple-darwin": "macos-latest",
    "x86_64-pc-windows-msvc": "windows-latest",
}
# What a change to the policy, the gate or a kernel crate must trigger the workflow for.
WATCHED = (
    "canonical/policies/kernel-dependencies.yaml",
    "core/gates/kernel_dependencies.py",
    "core/gates/kernel_workflow.py",
    "core/gates/rust_source_scan.py",
    "docs/architecture/kernel-language-split.md",
    "tests/unit/test_kernel_dependency_policy.py",
    ".github/workflows/rust.yml",
    "rust/Cargo.lock",
)

_PUNCTUATION = set("();<>|&")
_OPENERS = {"if", "case", "for", "while", "until", "select", "{"}
_CLOSERS = {"fi", "esac", "done", "}"}
_ENDS = {"exit", "return", "exec"}
_RUNNER = re.compile(r"\b(?:ubuntu|macos|windows)-[\w.]+")
_ENV_REFUSED = re.compile(r"^(CARGO|RUSTC|RUSTUP|RUSTFLAGS|RUSTDOC|PYTHON)", re.I)


@dataclass
class Line:
    """One logical line of a ``run`` script: its words, and whether it is a simple command that
    runs unconditionally and in order (``why`` says what stops it from being one)."""

    tokens: list[str]
    why: str = ""
    number: int = 0
    extra: list[str] = field(default_factory=list)

    @property
    def simple(self) -> bool:
        return not self.why


def _tokens(text: str) -> list[str]:
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    return list(lexer)


def _logical_lines(script: str) -> list[str]:
    out, pending = [], ""
    for physical in script.splitlines():
        joined = pending + physical
        if joined.rstrip().endswith("\\"):
            pending = joined.rstrip()[:-1] + " "
        else:
            out.append(joined)
            pending = ""
    if pending:
        out.append(pending)
    return out


def script_lines(script: str) -> list[Line]:
    """The command lines of a shell ``run`` script, each marked simple or with the reason it is not."""
    lines: list[Line] = []
    depth, parens, confused, dead = 0, 0, False, ""
    heredoc: str | None = None
    carried = ""
    for number, raw in enumerate(_logical_lines(script), 1):
        if heredoc is not None:
            if raw.strip() == heredoc:
                heredoc = None
            else:
                lines.append(Line(raw.split(), "it is in a here-document", number))
            continue
        text = carried + raw
        try:
            tokens = _tokens(text)
        except ValueError:  # a quote that is still open: the string goes on to the next line
            carried = text + "\n"
            continue
        carried = ""
        if not tokens:
            continue
        why = ""
        here = [t for t in tokens if t.startswith("<<") and not t.startswith("<<<")]
        if here:
            nxt = tokens.index(here[0]) + 1
            heredoc = tokens[nxt].lstrip("-") if nxt < len(tokens) else ""
            why = "it is in a here-document"
        before = depth
        for t in tokens:
            if t in _OPENERS or t == "(":
                depth, parens = depth + 1, parens + (t == "(")
            elif t in _CLOSERS or (t == ")" and parens):  # a `)` alone ends a `case` pattern
                depth, parens = depth - 1, parens - (t == ")")
        if depth < 0:
            confused = True
        if not why:
            if confused:
                why = "the script's block structure could not be followed"
            elif before != 0 or depth != 0:
                why = "it is inside a block (if, case, a loop, a function or a group)"
            elif dead:
                why = f"it comes after `{dead}`, which ends or relaxes the script"
            elif any(t and set(t) <= _PUNCTUATION for t in tokens):
                why = "it is chained, piped, backgrounded or redirected"
        lines.append(Line(tokens, why, number))
        if before == 0 and not dead:
            first = tokens[0]
            if first in _ENDS:
                dead = first
            elif first == "set" and any(t.startswith("+") for t in tokens[1:]):
                dead = "set +e"
    return lines


def _off(value: Any) -> bool:
    return value is None or value is False or (isinstance(value, str) and value.strip() == "false")


def _blockers(node: dict[str, Any], what: str) -> list[str]:
    """Why a job or step does not reliably run and fail the workflow when it fails."""
    out = []
    if "if" in node:
        out.append(f"{what} has `if: {node['if']}`")
    if not _off(node.get("continue-on-error")):
        out.append(f"{what} has `continue-on-error: {node['continue-on-error']}`")
    if "timeout-minutes" in node:
        t = node["timeout-minutes"]
        if isinstance(t, bool) or not isinstance(t, int) or t <= 0:
            out.append(f"{what} has `timeout-minutes: {t}`")
    shell = node.get("shell") or ((node.get("defaults") or {}).get("run") or {}).get("shell")
    if shell:
        out.append(f"{what} sets `shell: {shell}`, so the script is not read by the shell it names")
    for name in sorted(node.get("env") or {}):
        if _ENV_REFUSED.match(str(name)):
            out.append(f"{what} sets `{name}`, which changes how cargo or python behaves")
    return out


def _directory(step: dict, job: dict, doc: dict) -> str:
    value = step.get("working-directory")
    for scope in (job, doc):
        value = value or ((scope.get("defaults") or {}).get("run") or {}).get("working-directory")
    value = str(value or ".").replace("\\", "/").strip("/")
    return value if value not in ("", "./") else "."


def _build_deviations(tokens: list[str], crates: list[str]) -> list[str]:
    """How a ``cargo build`` line differs from ``cargo build [--locked] --frozen --offline -p <crate>...``."""
    rest = tokens[2:]
    out, packages, i = [], set(), 0
    while i < len(rest):
        word = rest[i]
        if word == "-p" and i + 1 < len(rest):
            packages.add(rest[i + 1])
            if rest[i + 1] not in crates:
                out.append(f"builds `-p {rest[i + 1]}`, which is not a kernel crate")
            i += 2
            continue
        if word not in ("--locked", "--frozen", "--offline"):
            out.append(f"has `{word}`, which the policy does not allow on this line")
        i += 1
    out += [f"lacks `{flag}`" for flag in ("--frozen", "--offline") if flag not in rest]
    out += [f"lacks `-p {c}`" for c in crates if c not in packages]
    return out


def _is_python(tokens: list[str]) -> bool:
    return bool(tokens) and Path(tokens[0]).stem in ("python", "python3", "py")


def _wanted(kind: str, tokens: list[str], crates: list[str]) -> bool:
    if kind == "fetch":
        return tokens == ["cargo", "fetch", "--locked"]
    if kind == "policy":
        return _is_python(tokens) and tokens[1:] == ["-m", "core.gates.kernel_dependencies"]
    return tokens[:2] == ["cargo", "build"] and not _build_deviations(tokens, crates)


def _mentions(kind: str, tokens: list[str], crates: list[str] = ()) -> bool:
    if kind == "fetch":
        return tokens[:2] == ["cargo", "fetch"]
    if kind == "policy":
        return "core.gates.kernel_dependencies" in tokens
    kernel = any(t in crates or t in ("--frozen", "--offline") for t in tokens)
    return kernel and any(a == "cargo" and b == "build" for a, b in zip(tokens, tokens[1:]))


_COMMAND = {
    "fetch": "`cargo fetch --locked`",
    "build": "`cargo build --frozen --offline` with `-p` for each kernel crate",
    "policy": "`python -m core.gates.kernel_dependencies`",
}
_CARGO_DIRECTORY = "rust"


def _requirement(
    kind: str, steps: list[dict], job: dict, doc: dict, crates: list[str]
) -> tuple[tuple[int, int] | None, list[str]]:
    """The position (step, line) of the command that meets ``kind``, or the reasons none does."""
    reasons: list[str] = []
    want_dir = "." if kind == "policy" else _CARGO_DIRECTORY
    for index, step in enumerate(steps):
        if not isinstance(step, dict) or "run" not in step:
            continue
        for line in script_lines(str(step["run"])):
            if not _mentions(kind, line.tokens, crates):
                continue
            where = f"step {index + 1}"
            if not line.simple:
                reasons.append(
                    f"the {kind} line of {where} is not a command of its own: {line.why}"
                )
                continue
            if kind == "build" and line.tokens[:2] == ["cargo", "build"]:
                dev = _build_deviations(line.tokens, crates)
                if dev:
                    reasons.append(f"the `cargo build` line of {where} " + ", ".join(dev))
                    continue
            elif not _wanted(kind, line.tokens, crates):
                reasons.append(
                    f"the line `{' '.join(line.tokens)}` of {where} is not {_COMMAND[kind]}"
                )
                continue
            blocked = _blockers(step, where)
            if _directory(step, job, doc) != want_dir:
                blocked.append(f"{where} runs in `{_directory(step, job, doc)}`, not `{want_dir}`")
            if blocked:
                reasons += blocked
                continue
            return (index, line.number), []
    return None, reasons or [f"no step runs {_COMMAND[kind]} as a command of its own"]


def _trigger_problems(doc: dict[str, Any], files: list[str]) -> list[str]:
    from core.gates.rust_local import triggers  # rust_local imports the gate that imports this

    on = doc.get("on", doc.get(True))
    if not isinstance(on, dict):
        return ["the workflow has no `on:` table with push and pull_request"]
    out = []
    for event in ("push", "pull_request"):
        if event not in on:
            out.append(f"the workflow does not run on `{event}`")
            continue
        config = on[event] if isinstance(on[event], dict) else {}
        for key in ("paths-ignore", "branches-ignore"):
            if key in config:
                out.append(f"`on.{event}` has `{key}`, which can skip the kernel checks")
        branches = config.get("branches")
        if branches is not None and "main" not in branches:
            out.append(f"`on.{event}` does not run for `main`")
        paths = config.get("paths")
        if paths is not None:
            hit = set(triggers(files, list(paths)))
            out += [f"`on.{event}.paths` does not cover `{f}`" for f in files if f not in hit]
    return out


def _runner_problems(job: dict[str, Any], targets: list[str]) -> list[str]:
    out = []
    runs_on = job.get("runs-on")
    if not isinstance(runs_on, str) or runs_on.replace(" ", "") != "${{matrix.os}}":
        out.append(f"`runs-on` is `{runs_on}`, not `${{{{ matrix.os }}}}`")
    matrix = (job.get("strategy") or {}).get("matrix")
    if not isinstance(matrix, dict) or "os" not in matrix:
        return out + ["the job has no `strategy.matrix.os`"]
    if "exclude" in matrix:
        out.append("`strategy.matrix.exclude` can remove a runner and is not allowed")
    value = matrix["os"]
    runners = set(value) if isinstance(value, list) else set(_RUNNER.findall(str(value)))
    for target in targets:
        wanted = RUNNER_FOR_TARGET.get(target)
        if wanted is None:
            out.append(f"no runner is known for the shipped target `{target}`")
        elif wanted not in runners:
            out.append(f"the matrix has no `{wanted}` runner for the shipped target `{target}`")
    return out


def workflow_problems(
    workflow_text: str,
    crates: list[str],
    targets: list[str] | None = None,
    job_name: str = CI_JOB,
) -> list[str]:
    """What the Rust workflow must do for the kernel crates, and does not (see the module docstring)."""
    try:
        doc = yaml.safe_load(workflow_text) or {}
    except yaml.YAMLError as exc:
        return [f"{WORKFLOW_NAME} is not valid YAML: {exc}"]
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    job = (jobs or {}).get(job_name)
    if not isinstance(job, dict):
        return [f"{WORKFLOW_NAME} has no job '{job_name}', so nothing builds the kernel crates"]
    steps = [s for s in job.get("steps") or []]
    missing: list[str] = []
    missing += _blockers({k: v for k, v in job.items() if k != "steps"}, "the job")
    missing += _blockers({k: v for k, v in doc.items() if k == "env"}, "the workflow")
    missing += _runner_problems(job, targets or list(RUNNER_FOR_TARGET))
    found: dict[str, tuple[int, int] | None] = {}
    for kind in ("fetch", "build", "policy"):
        index, reasons = _requirement(kind, steps, job, doc, crates)
        found[kind] = index
        missing += reasons
    if found["fetch"] is not None and found["build"] is not None:
        if found["fetch"] >= found["build"]:
            missing.append("`cargo fetch --locked` runs after the kernel build, not before it")
    watched = list(WATCHED) + [f"rust/{c}/src/lib.rs" for c in crates]
    missing += _trigger_problems(doc, watched)
    if not missing:
        return []
    return [
        f"{WORKFLOW_NAME}: job '{job_name}' must run `cargo fetch --locked`, then `cargo build "
        f"--frozen --offline` with -p for each of {', '.join(crates)}, and "
        f"`python -m core.gates.kernel_dependencies`, each as a command line of its own in a step "
        f"that always runs, and the workflow must run on push and pull_request for the files "
        f"above; it does not: " + "; ".join(missing)
    ]
