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

import json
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
    "rust/Cargo.toml",
    # What cargo and rustup read from outside a manifest: a config file or a toolchain pin
    # changes what builds the crates (see ``source_config_problems`` in the gate).
    "rust/.cargo/config.toml",
    "rust/.cargo/config",
    ".cargo/config.toml",
    ".cargo/config",
    "rust-toolchain",
    "rust-toolchain.toml",
)

_PUNCTUATION = set("();<>|&")
_OPENERS = {"if", "case", "for", "while", "until", "select", "{"}
_CLOSERS = {"fi", "esac", "done", "}"}
_ENDS = {"exit", "return", "exec", "trap"}
# The one environment variable the workflow, the job and a step that carries the policy may set.
# Anything else (PATH, HOME, LD_PRELOAD, BASH_ENV, GIT_CONFIG_*, CARGO_*, RUSTC_*, PYTHON*) changes
# what the build or the gate runs, so the list is the allowed names and not the refused ones.
_ENV_ALLOWED = ("FORCE_JAVASCRIPT_ACTIONS_TO_NODE24",)
_CHECKOUT_REFUSED = ("ref", "repository", "path")
# The one matrix the workflow uses that is not a literal list: a pull request builds on the first
# list, everything else (a push to main, a manual run) on the second.
_MATRIX_EXPRESSION = re.compile(
    r"^\$\{\{\s*fromJSON\(\s*github\.event_name\s*==\s*'pull_request'\s*&&\s*"
    r"'(\[[^']*\])'\s*\|\|\s*'(\[[^']*\])'\s*\)\s*\}\}$"
)
_GITHUB_ENV_FILE = re.compile(r"GITHUB_(?:ENV|PATH)\b")
_CARGO_CONFIG_TEXT = re.compile(r"\.cargo[/\\]config", re.I)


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
    lexer.commenters = ""  # comments are already gone (``_strip_comments``); ``a#b`` is a word
    return list(lexer)


_WORD_START = " \t\n;|&("
_HEREDOC_START = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")


def _strip_comments(script: str) -> str:
    """``script`` without its comments. A ``#`` starts one only at the start of a word, outside
    quotes and not escaped (``$#`` and ``a#b`` are not comments); the newline stays. This has to
    come before the continuation lines are joined: a comment that ends in a backslash does not
    continue onto the next line, so a command there still runs where it stands. A here-document's
    body is copied as it is."""
    out: list[str] = []
    i, n, quote = 0, len(script), ""
    heredocs: list[str] = []
    while i < n:
        c = script[i]
        if quote == "'":
            quote = "" if c == "'" else quote
        elif c == "\\":
            out.append(script[i : i + 2])
            i += 2
            continue
        elif quote == '"':
            quote = "" if c == '"' else quote
        elif c in "'\"":
            quote = c
        elif c == "#" and (i == 0 or script[i - 1] in _WORD_START):
            while i < n and script[i] != "\n":
                i += 1
            continue
        elif c == "<" and script.startswith("<<<", i):  # a here-string has no body
            out.append("<<<")
            i += 3
            continue
        elif c == "<" and script.startswith("<<", i):
            start = _HEREDOC_START.match(script, i)
            if start:
                heredocs.append(start.group(2))
                out.append(start.group(0))
                i = start.end()
                continue
        elif c == "\n" and heredocs:
            out.append(c)
            i += 1
            for word in heredocs:
                while i < n:
                    end = script.find("\n", i)
                    end = n if end < 0 else end
                    out.append(script[i : end + 1])
                    done = script[i:end].strip() == word
                    i = end + 1
                    if done:
                        break
            heredocs = []
            continue
        out.append(c)
        i += 1
    return "".join(out)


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
    for number, raw in enumerate(_logical_lines(_strip_comments(script)), 1):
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
                why = f"it comes after `{dead}`, which can end or relax the script before it"
            elif any(t and set(t) <= _PUNCTUATION for t in tokens):
                why = "it is chained, piped, backgrounded or redirected"
        lines.append(Line(tokens, why, number))
        dead = dead or _ends_script(tokens)
    return lines


def _ends_script(tokens: list[str]) -> str:
    """The word in ``tokens`` that can end the script early or relax its error handling (``exit``,
    ``return``, ``exec``, ``trap``, ``set +e``) wherever it stands in the line, or ``""``. After
    ``;``, ``&&``, ``||`` or inside an ``if`` it still means a later command may never run."""
    for i, t in enumerate(tokens):
        if t in _ENDS:
            return t
        if t == "set" and any(
            u.startswith("+") for u in tokens[i + 1 :] if not set(u) <= _PUNCTUATION
        ):
            return "set +e"
    return ""


class _UniqueKeys(yaml.SafeLoader):
    """``yaml.safe_load`` that refuses a mapping with the same key twice (PyYAML keeps the last,
    so a second ``run:`` would replace the one the reader checked)."""


def _no_duplicate_keys(loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False):
    seen: set[Any] = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"the key {key!r} appears twice", key_node.start_mark
                )
            seen.add(key)
        except TypeError:  # a key that cannot be hashed cannot be a duplicate of one that was
            continue
    return yaml.SafeLoader.construct_mapping(loader, node, deep)


_UniqueKeys.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_duplicate_keys)


def _off(value: Any) -> bool:
    return value is None or value is False or (isinstance(value, str) and value.strip() == "false")


def _table(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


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
    shell = node.get("shell") or _table(_table(node.get("defaults")).get("run")).get("shell")
    if shell:
        out.append(f"{what} sets `shell: {shell}`, so the script is not read by the shell it names")
    if "env" in node:
        env = node["env"]
        if not isinstance(env, dict):
            out.append(f"{what} sets `env` to something that is not a table of variables")
        else:
            for name in sorted(str(n) for n in env if str(n) not in _ENV_ALLOWED):
                out.append(
                    f"{what} sets `{name}`; the only variable the policy allows is "
                    f"{', '.join(_ENV_ALLOWED)}, because any other can change what the build or "
                    f"the gate runs"
                )
    return out


def _job_problems(name: str, jobs: dict[str, Any], seen: tuple[str, ...] = ()) -> list[str]:
    """A job the job ``name`` needs that can be skipped skips ``name`` with it."""
    needs = _table(jobs.get(name)).get("needs")
    if needs is None:
        return []
    if isinstance(needs, str):
        needs = [needs]
    if not isinstance(needs, list):
        return [f"job '{name}' has a `needs` that is not a list of job names"]
    out: list[str] = []
    for need in needs:
        if need in seen or need == name:
            continue
        dep = jobs.get(need)
        if not isinstance(dep, dict):
            out.append(f"job '{name}' needs '{need}', which the workflow does not define")
            continue
        if "if" in dep:
            out.append(
                f"job '{name}' needs '{need}', which has `if: {dep['if']}`: when it is skipped "
                f"so is '{name}'"
            )
        out += _job_problems(need, jobs, seen + (name,))
    return out


def _step_problems(steps: list[Any]) -> list[str]:
    """What a step of the job, required or not, can do to the ones that follow: write the
    environment files, write a cargo config, or check out other code than the commit under test."""
    out: list[str] = []
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            continue
        where = f"step {index + 1}"
        run = str(step.get("run", ""))
        if _GITHUB_ENV_FILE.search(run):
            out.append(f"{where} writes $GITHUB_ENV or $GITHUB_PATH, which changes later steps")
        if _CARGO_CONFIG_TEXT.search(run):
            out.append(f"{where} names a cargo config file, which could change how cargo builds")
        uses = str(step.get("uses", ""))
        if uses.startswith("actions/checkout"):
            for key in _CHECKOUT_REFUSED:
                if key in _table(step.get("with")):
                    out.append(
                        f"{where} checks out with `{key}`, which is not the commit under test"
                    )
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
    return bool(tokens) and tokens[0] in ("python", "python3", "py")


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
        lines = script_lines(str(step["run"]))
        for line in lines:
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
            if len(lines) != 1:
                reasons.append(
                    f"{where} runs {len(lines)} command lines, and the {kind} line is not the "
                    f"only one: anything before or after it (an export, a ulimit, a function, a "
                    f"cd, a source) can change what it does"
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
        for key in ("paths-ignore", "branches-ignore", "types", "tags", "tags-ignore"):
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


def _matrix_runners(value: Any) -> tuple[list[str], list[str]] | None:
    """The runners ``matrix.os`` names for a pull request and for everything else, or ``None``
    when it is neither a literal list nor the one expression the workflow uses."""
    if isinstance(value, list):
        return (value, value) if all(isinstance(r, str) for r in value) else None
    match = _MATRIX_EXPRESSION.match(value.strip()) if isinstance(value, str) else None
    if not match:
        return None
    try:
        short, full = json.loads(match.group(1)), json.loads(match.group(2))
    except ValueError:
        return None
    if all(isinstance(r, str) for r in short + full):
        return short, full
    return None


def _runner_problems(job: dict[str, Any], targets: list[str]) -> list[str]:
    out = []
    runs_on = job.get("runs-on")
    if not isinstance(runs_on, str) or runs_on.replace(" ", "") != "${{matrix.os}}":
        out.append(f"`runs-on` is `{runs_on}`, not `${{{{ matrix.os }}}}`")
    matrix = _table(job.get("strategy")).get("matrix")
    if not isinstance(matrix, dict) or "os" not in matrix:
        return out + ["the job has no `strategy.matrix.os`"]
    if "exclude" in matrix:
        out.append("`strategy.matrix.exclude` can remove a runner and is not allowed")
    runners = _matrix_runners(matrix["os"])
    if runners is None:
        return out + [
            "`strategy.matrix.os` is neither a literal list of runners nor the expression "
            "`fromJSON(github.event_name == 'pull_request' && '[..]' || '[..]')` the workflow "
            "uses, so what it runs on cannot be read"
        ]
    short, full = runners
    if not short:
        out.append("`strategy.matrix.os` is empty for a pull request, so no job runs there")
    for target in targets:
        wanted = RUNNER_FOR_TARGET.get(target)
        if wanted is None:
            out.append(f"no runner is known for the shipped target `{target}`")
        elif wanted not in full:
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
        doc = yaml.load(workflow_text, Loader=_UniqueKeys) or {}
    except yaml.YAMLError as exc:
        return [f"{WORKFLOW_NAME} is not valid YAML: {exc}"]
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    job = (jobs or {}).get(job_name)
    if not isinstance(job, dict):
        return [f"{WORKFLOW_NAME} has no job '{job_name}', so nothing builds the kernel crates"]
    steps = [s for s in job.get("steps") or []]
    missing: list[str] = []
    missing += _blockers({k: v for k, v in job.items() if k != "steps"}, "the job")
    missing += _blockers({k: v for k, v in doc.items() if k in ("env", "defaults")}, "the workflow")
    missing += _job_problems(job_name, jobs)
    for key in ("container", "services"):
        if key in job:
            missing.append(
                f"the job has `{key}`, which runs it somewhere other than on the runner it names"
            )
    missing += _step_problems(steps)
    missing += _runner_problems(job, targets or list(RUNNER_FOR_TARGET))
    found: dict[str, tuple[int, int] | None] = {}
    for kind in ("fetch", "build", "policy"):
        index, reasons = _requirement(kind, steps, job, doc, crates)
        found[kind] = index
        missing += reasons
    if found["fetch"] is not None and found["build"] is not None:
        if found["fetch"] >= found["build"]:
            missing.append("`cargo fetch --locked` runs after the kernel build, not before it")
    watched = list(WATCHED)
    for c in crates:
        watched += [f"rust/{c}/src/lib.rs", f"rust/{c}/Cargo.toml", f"rust/{c}/build.rs"]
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
