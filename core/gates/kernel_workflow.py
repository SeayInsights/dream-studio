"""What the Rust workflow must do for the kernel crates, read from parsed YAML and pinned text.

The kernel dependency policy (``core.gates.kernel_dependencies``) is only as strong as the CI job
that runs it and builds the kernel crates from the lock with the network off. The first reader of
this file parsed the shell of every ``run`` script (a tokenizer, comment stripping, continuation
joining, here-documents...) and each round of review found one more way a script can say
something the tokenizer reads differently. The pinning below does not read shell at all (the one
reader of shell commands here is ``cargo_builds``, at the end of the file, which refuses what it
does not understand instead of passing it):

* the workflow is parsed as YAML (a mapping with the same key twice is refused);
* ``workflow.steps`` of ``canonical/policies/kernel-dependencies.yaml`` pins the job's first steps,
  up to and including the kernel build, in order, as the mappings they are: the same keys with the
  same values, so a step that gains an ``if``, an ``env``, a ``shell`` or a ``continue-on-error``,
  a changed ``working-directory`` or ``with``, or another command, is not the pinned step. The
  text of ``run`` is compared whole, with only the white space at the ends of its lines (and the
  newlines at its end) left out; no line of it is interpreted, so there is nothing for a comment, a
  continuation, a quote or a here-document to hide in. An action is pinned by name, and its
  version must be a full commit hash (a bump of the hash is not a policy change). A missing,
  extra, reordered or changed step in that prefix is refused;
* what is not a step stays structural, on the parsed mapping: the job exists and has no ``if``,
  ``continue-on-error``, ``container`` or ``services``, and no ``env`` or ``shell`` beyond the one
  harmless variable, a positive ``timeout-minutes`` at most, the default working directory
  ``rust`` and the jobs it ``needs`` can run; the job runs on every runner the shipped targets
  need and no matrix ``exclude`` takes one away; the workflow runs on ``push`` and
  ``pull_request`` with ``paths`` that cover the policy, the gate, the sources it reads, the
  document and the test.

What is not claimed is listed under ``not_covered`` in the policy: the steps after the kernel
build (nothing the kernel checks depends on them), the other workflows, and what the runner or an
action pinned by hash does.
"""

from __future__ import annotations

import json
import posixpath
import re
import shlex
import tomllib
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
    "docs/architecture/kernel-language-split.md",
    "tests/unit/test_kernel_dependency_policy.py",
    ".github/workflows/rust.yml",
    # Every workflow is read for the cargo commands that compile the shipped binary (``shipped``).
    ".github/workflows/ci.yml",
    ".github/workflows/kernel-spark.yml",
    ".github/workflows/release.yml",
    "rust/Cargo.lock",
    "rust/Cargo.toml",
    # The source checker the gate runs (rust/** covers the rest of its crate).
    "rust/ds-kernel-scan/src/lib.rs",
    "rust/ds-kernel-scan/tests/planted.txt",
    # What cargo and rustup read from outside a manifest: a config file or a toolchain pin
    # changes what builds the crates (see ``source_config_problems`` in the gate).
    "rust/.cargo/config.toml",
    "rust/.cargo/config",
    ".cargo/config.toml",
    ".cargo/config",
    "rust-toolchain",
    "rust-toolchain.toml",
)

# The one environment variable the workflow and the job may set. Anything else (PATH, HOME,
# LD_PRELOAD, BASH_ENV, GIT_CONFIG_*, CARGO_*, RUSTC_*, PYTHON*) changes what the build or the gate
# runs, so the list is the allowed names and not the refused ones.
_ENV_ALLOWED = ("FORCE_JAVASCRIPT_ACTIONS_TO_NODE24",)
# The one matrix the workflow uses that is not a literal list: a pull request builds on the first
# list, everything else (a push to main, a manual run) on the second.
_MATRIX_EXPRESSION = re.compile(
    r"^\$\{\{\s*fromJSON\(\s*github\.event_name\s*==\s*'pull_request'\s*&&\s*"
    r"'(\[[^']*\])'\s*\|\|\s*'(\[[^']*\])'\s*\)\s*\}\}$"
)
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
# The default directory the cargo steps run in; a pinned step that sets none runs here.
_CARGO_DIRECTORY = "rust"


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
    """Why a job or the workflow does not reliably run and fail when a step fails."""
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
        out.append(f"{what} sets `shell: {shell}`, so a script is not read by the shell it names")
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


def _run_text(text: str) -> str:
    """``run`` as it is compared: the white space at the ends of its lines, and the newlines at
    its end, are left out. Nothing else about it is."""
    return "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").split("\n")).strip("\n")


def _same_step(step: Any, pin: dict[str, Any]) -> list[str]:
    """How ``step`` differs from the mapping ``pin``: one phrase per key. Empty means it is the step."""
    if not isinstance(step, dict):
        return ["it is not a mapping"]
    out = []
    for key in sorted(set(step) | set(pin), key=str):
        if key not in step:
            out.append(f"lacks `{key}`")
        elif key not in pin:
            out.append(f"has `{key}: {step[key]}`, which the policy does not pin")
        elif key == "uses":
            action, _, ref = str(step[key]).partition("@")
            if action != pin[key]:
                out.append(f"uses `{step[key]}` where the policy pins `{pin[key]}`")
            elif not _COMMIT.match(ref):
                out.append(f"uses `{step[key]}`, which is not pinned to a full commit hash")
        elif key == "run":
            if not isinstance(step[key], str) or _run_text(step[key]) != _run_text(str(pin[key])):
                out.append(f"has a `run` that differs from the pinned one: {step[key]!r}")
        elif step[key] != pin[key]:
            out.append(f"has `{key}: {step[key]}` where the policy pins `{pin[key]}`")
    return out


def _step_label(index: int, pin: dict[str, Any]) -> str:
    return f"step {index + 1} ({pin.get('name') or pin.get('uses') or 'unnamed'})"


def pin_problems(steps: list[Any], pins: list[dict[str, Any]]) -> list[str]:
    """The job's first steps against the pinned ones, in order."""
    out: list[str] = []
    for index, pin in enumerate(pins):
        label = _step_label(index, pin)
        if index >= len(steps):
            out.append(f"{label} is missing: the job has only {len(steps)} steps")
            continue
        out += [f"{label} {why}" for why in _same_step(steps[index], pin)]
    return out


def coverage_problems(pins: list[dict[str, Any]] | None, kernel_crates: list[str]) -> list[str]:
    """What the pinned steps must contain for the pin to mean anything: the policy gate, the locked
    fetch and a frozen offline build of each kernel crate. This reads the policy's own text, not
    the workflow, so a policy edited down to nothing is caught where it is edited."""
    runs = [_run_text(str(p["run"])) for p in pins or [] if isinstance(p, dict) and "run" in p]
    out = []
    for command in ("python -m core.gates.kernel_dependencies", "cargo fetch --locked"):
        if command not in runs:
            out.append(f"`workflow.steps` pins no step that runs exactly `{command}`")
    builds = [r for r in runs if r.startswith("cargo build ") and "\n" not in r]
    for crate in kernel_crates:
        if not any(re.search(rf"(^|\s)-p {re.escape(crate)}(\s|$)", r) for r in builds):
            out.append(f"`workflow.steps` pins no `cargo build` of the kernel crate `{crate}`")
    for flag in ("--locked", "--frozen", "--offline"):
        if not any(re.search(rf"(^|\s){flag}(\s|$)", r) for r in builds):
            out.append(f"`workflow.steps` pins no `cargo build` with `{flag}`")
    return out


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


def _directory_problems(job: dict[str, Any]) -> list[str]:
    """The pinned steps that set no ``working-directory`` run in the job's default one, so it is
    pinned: ``rust`` and nothing else in ``defaults.run``."""
    defaults = job.get("defaults")
    if defaults != {"run": {"working-directory": _CARGO_DIRECTORY}}:
        return [
            f"the job's `defaults` is {defaults!r}, not a `run` table with only "
            f"`working-directory: {_CARGO_DIRECTORY}`"
        ]
    return []


def workflow_problems(
    workflow_text: str,
    crates: list[str],
    targets: list[str] | None = None,
    job_name: str = CI_JOB,
    pins: list[dict[str, Any]] | None = None,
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
    steps = job.get("steps")
    missing: list[str] = []
    if not pins:
        missing.append(
            "the policy pins no steps (`workflow.steps`), so nothing says what the job runs"
        )
    if not isinstance(steps, list):
        missing.append("the job has no list of steps")
        steps = []
    missing += _blockers({k: v for k, v in job.items() if k != "steps"}, "the job")
    missing += _blockers({k: v for k, v in doc.items() if k in ("env", "defaults")}, "the workflow")
    missing += _job_problems(job_name, jobs)
    for key in ("container", "services"):
        if key in job:
            missing.append(
                f"the job has `{key}`, which runs it somewhere other than on the runner it names"
            )
    missing += _directory_problems(job)
    missing += _runner_problems(job, targets or list(RUNNER_FOR_TARGET))
    missing += pin_problems(steps, list(pins or []))
    watched = list(WATCHED)
    for c in crates:
        watched += [f"rust/{c}/src/lib.rs", f"rust/{c}/Cargo.toml", f"rust/{c}/build.rs"]
    missing += _trigger_problems(doc, watched)
    if not missing:
        return []
    return [
        f"{WORKFLOW_NAME}: job '{job_name}' must run the steps the policy pins (`workflow.steps`: "
        f"the policy gate, `cargo fetch --locked` and the frozen offline build of "
        f"the kernel crates) exactly, as the first steps of a job that always runs, and the "
        f"workflow must run on push and pull_request for the files above; it does not: "
        + "; ".join(missing)
    ]


# --- the cargo commands of every workflow: which crates a workflow compiles for release ----------
#
# The reader above pins the steps of one job and reads no shell. This one is the other half of the
# promise that what is compiled into the shipped binary is held to the policy, and it has to read
# commands: ``cargo build --release -p X`` is spelled a dozen ways (``-r``, ``--package X``,
# ``--profile release``, ``-p=X``, ``-pX``, ``--workspace``, no ``-p`` at all in a workspace whose
# root is virtual, ``cargo install --path``, ``cargo run``, ``cargo rustc``, ``cargo +stable
# build``, a continuation line, another workflow file), and a reader of one spelling is silent about
# the rest. So it fails closed: every ``cargo`` in a ``run`` of every file under
# ``.github/workflows`` is found (the word as a token anywhere in a command, also inside a
# ``bash -c`` string), and one that builds, installs or runs code is either read to the packages
# it names, in the workspace it runs in, or refused as a form the gate does not read, never skipped.
#
# What stays outside, on purpose: ``test``, ``clippy``, ``fmt``, ``check``, ``fetch``, ``tree``,
# ``metadata``, ``doc``, ``clean``, ``bench``, ``vendor`` and the other commands of ``_NOT_A_BUILD``
# are not release builds of a shipped binary; a ``cargo`` command that is neither those nor a build
# is refused until it is classified here. A build with no release profile (``cargo build -p X``, ``cargo
# run``) is read, so a form that cannot be read is refused, but compiles a debug binary nothing
# ships: it names no ``shipped`` crate. Not read: a script file a step runs, a local action, an
# action that is not named like cargo, ``with.script`` of any action, a build tool that is not cargo
# (``cross``, ``maturin``), a command in another shell's syntax and a here-document body.

WORKFLOWS_DIR = Path(".github/workflows")

# A cargo command that compiles code: ``install`` is always a release build unless ``--debug``;
# the others are one only with ``--release``, ``-r`` or a ``--profile`` other than dev, test, bench.
_BUILDS = frozenset({"build", "b", "install", "run", "r", "rustc", "rustdoc", "package", "publish"})
_NOT_A_BUILD = frozenset(
    {
        "test", "t", "clippy", "fmt", "check", "c", "fetch", "tree", "metadata", "doc", "d",
        "clean", "bench", "vendor", "update", "generate-lockfile", "locate-project",
        "verify-project", "version", "help", "search", "add", "remove", "rm",
    }
)  # fmt: skip
# Before the subcommand cargo takes only these (a toolchain ``+stable`` is skipped too).
_GLOBAL_FLAGS = frozenset(
    {"--locked", "--frozen", "--offline", "-v", "-vv", "-vvv", "-q", "--quiet", "--verbose"}
)
_SEPARATOR = re.compile(r"^[();&|]+$")
_REDIRECT = re.compile(r"^\d*[<>]+[&|]?\d*$")
_PLAIN_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
_PLAIN_DIR = re.compile(r"^[A-Za-z0-9_.-]+$")
_UNREAD = ("$", "`")


class _Refused(Exception):
    """A cargo command the gate does not read: the text is the reason."""


def _tokens(line: str) -> list[str]:
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = "#"
    return list(lexer)


def _is_cargo(token: str) -> bool:
    base = re.split(r"[\\/]", token)[-1].lower()
    return base in ("cargo", "cargo.exe")


def _cargo_commands(script: str) -> tuple[list[list[str]], bool]:
    """The argument list of every ``cargo`` in a shell script, and whether the script moves to
    another directory (``cd``, ``pushd``). A line that cannot be split into words and mentions
    cargo is returned as the command ``["?"]``, which is refused."""
    commands: list[list[str]] = []
    moves = False
    joined = re.sub(r"\\\r?\n", " ", script.replace("\r\n", "\n"))
    for line in joined.split("\n"):
        try:
            tokens = _tokens(line)
        except ValueError:
            if re.search(r"\bcargo\b", line):
                commands.append(["?"])
            continue
        words: list[str] = []
        skip = False
        for token in tokens:
            if skip:
                skip = False
                continue
            if _REDIRECT.match(token):  # `> file`, `2>&1`: the word after it is not an argument
                skip = not token[-1].isdigit()
                continue
            words.append(token)
        parts: list[list[str]] = [[]]
        for token in words:
            if _SEPARATOR.match(token):
                parts.append([])
            else:
                parts[-1].append(token)
        for part in parts:
            moves = moves or any(word in ("cd", "pushd", "popd") for word in part)
            for at, word in enumerate(part):
                if _is_cargo(word):
                    commands.append(part[at + 1 :])
                elif re.fullmatch(r"\$\{?CARGO\}?", word):
                    commands.append(["$CARGO"])
                elif re.search(r"\bcargo\s", word):  # bash -c "cargo build ...", eval, sh -c
                    inner, inner_moves = _cargo_commands(word)
                    commands += inner
                    moves = moves or inner_moves
    return commands, moves


def _plain_directory(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _Refused(f"{what} is not a directory name")
    path = posixpath.normpath(value.strip().replace("\\", "/"))
    parts = [] if path == "." else path.split("/")
    if (
        value.strip().startswith("/")
        or ".." in parts
        or not all(_PLAIN_DIR.match(p) for p in parts)
    ):
        raise _Refused(f"{what} `{value}` is not a plain directory of the repository")
    return path


def _manifest(repo_root: Path, directory: str) -> dict[str, Any] | None:
    try:
        return tomllib.loads((repo_root / directory / "Cargo.toml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None


def _climb(directory: str) -> list[str]:
    """``rust/a`` -> ``["rust/a", "rust", "."]``."""
    out = [directory]
    while out[-1] != ".":
        out.append(posixpath.dirname(out[-1]) or ".")
    return out


def _workspace_of(repo_root: Path, directory: str) -> tuple[str, dict[str, Any] | None]:
    """The directory of the cargo workspace a command run in ``directory`` builds in, and the
    manifest cargo finds first (the package it builds when no ``-p`` is given)."""
    nearest: dict[str, Any] | None = None
    first = None
    for candidate in _climb(directory):
        manifest = _manifest(repo_root, candidate)
        if manifest is None:
            continue
        if nearest is None:
            nearest, first = manifest, candidate
        if "workspace" in manifest:
            return candidate, nearest
    if first is None:
        raise _Refused(f"no Cargo.toml is at or above `{directory}`")
    return first, nearest


class _Build:
    """What one cargo command that compiles code asks for."""

    def __init__(self) -> None:
        self.packages: list[str] = []
        self.exclude: list[str] = []
        self.workspace = False
        self.release = False
        self.debug = False
        self.profile: str | None = None
        self.manifest_path: str | None = None
        self.path: str | None = None
        self.named_target = False
        self.positional: list[str] = []


def _plain_name(value: str, what: str) -> str:
    if not _PLAIN_NAME.match(value):
        raise _Refused(
            f"{what} `{value}` is not one plain crate name (a glob, a version, a variable or an "
            f"expression is not read)"
        )
    return value


_VALUED = ("--package", "--exclude", "--profile", "--manifest-path", "--path")
# An option that changes what is built, or where the code comes from, in a way not modelled here.
_REFUSED_OPTIONS = ("--config", "--git", "--registry", "--index", "--root", "--target-dir")
_TARGET_OPTIONS = (
    "--bin", "--bins", "--lib", "--example", "--examples", "--test", "--tests", "--bench",
    "--benches", "--all-targets",
)  # fmt: skip


def _read_build(args: list[str]) -> _Build:
    """The options of a build command that decide which packages it compiles, and how."""
    build = _Build()
    own = args[: args.index("--")] if "--" in args else args  # after `--` is the program's own
    for token in own:
        if any(mark in token for mark in _UNREAD):
            raise _Refused(f"`{token}` is a variable or a substitution, which is not read")
    at = 0
    while at < len(own):
        token = own[at]
        name = token.split("=", 1)[0]
        if token.startswith("--"):
            if name in _VALUED:
                if "=" in token:
                    value = token.split("=", 1)[1]
                elif at + 1 < len(own):
                    at += 1
                    value = own[at]
                else:
                    raise _Refused(f"`{token}` has no value")
                if name == "--package":
                    build.packages.append(_plain_name(value, "`--package`"))
                elif name == "--exclude":
                    build.exclude.append(_plain_name(value, "`--exclude`"))
                elif name == "--profile":
                    build.profile = _plain_name(value, "`--profile`")
                elif name == "--manifest-path":
                    build.manifest_path = value
                else:
                    build.path = value
            elif name in _REFUSED_OPTIONS:
                raise _Refused(f"`{name}` can change what is built or where it comes from")
            elif name in ("--workspace", "--all"):
                build.workspace = True
            elif name == "--release":
                build.release = True
            elif name == "--debug":
                build.debug = True
            elif name in _TARGET_OPTIONS:
                build.named_target = True
        elif token.startswith("-") and len(token) > 1:
            # A cluster of short flags: `-r`, `-p X`, `-pX`, `-p=X`, `-rp X`, `-j4`, `-F feat`.
            cluster = token[1:]
            for index, char in enumerate(cluster):
                if char in "ZC":
                    raise _Refused(f"`{token}` can change what is built")
                if char == "r":
                    build.release = True
                elif char in "pFj":
                    value = cluster[index + 1 :].lstrip("=")
                    if not value:
                        if at + 1 >= len(own):
                            raise _Refused(f"`{token}` has no value")
                        at += 1
                        value = own[at]
                    if char == "p":
                        build.packages.append(_plain_name(value, "`-p`"))
                    break
        else:
            build.positional.append(token)
        at += 1
    return build


def _subcommand(args: list[str]) -> tuple[str, list[str]]:
    at = 0
    while at < len(args):
        token = args[at]
        if token.startswith("+") or token in _GLOBAL_FLAGS:
            at += 1
        elif token == "--color" and at + 1 < len(args):
            at += 2
        elif token.startswith("--color="):
            at += 1
        elif token.startswith("-"):
            raise _Refused(f"`{token}` before the subcommand is not a form the gate reads")
        elif not re.match(r"^[a-z][a-z0-9-]*$", token):
            raise _Refused(f"the subcommand `{token}` is not a word the gate reads")
        else:
            return token, args[at + 1 :]
    raise _Refused("it has no subcommand")


def _package_name(repo_root: Path, directory: str) -> str:
    package = (_manifest(repo_root, directory) or {}).get("package")
    if not isinstance(package, dict) or not isinstance(package.get("name"), str):
        raise _Refused(f"`{directory}` has no Cargo.toml with a [package] name")
    return package["name"]


def _inside(directory: str) -> str:
    if directory == ".." or directory.startswith("../"):
        raise _Refused(f"`{directory}` is outside the repository")
    return directory


def _judge(
    args: list[str], directory: str, repo_root: Path, members: list[str], moved: bool
) -> tuple[bool, str, set[str]] | None:
    """What one ``cargo`` command compiles: ``(release, workspace directory, packages)``, or
    ``None`` for a command that does not build a binary of this repository. Raises ``_Refused``
    for a form that is not read."""
    if args == ["?"]:
        raise _Refused("the line cannot be split into words: an unclosed quote")
    if args == ["$CARGO"]:
        raise _Refused("cargo is run through a variable")
    command, rest = _subcommand(args)
    if command in _NOT_A_BUILD:
        return None
    if command not in _BUILDS:
        raise _Refused(f"`cargo {command}` is neither a build nor a command the gate sets aside")
    if moved:
        raise _Refused("the step changes directory, so where the build runs is not read")
    build = _read_build(rest)
    cwd = directory
    if build.manifest_path is not None:
        manifest = _plain_directory(build.manifest_path, "`--manifest-path`")
        if posixpath.basename(manifest) != "Cargo.toml":
            raise _Refused("`--manifest-path` does not name a Cargo.toml")
        cwd = _inside(posixpath.normpath(posixpath.join(directory, posixpath.dirname(manifest))))
    if command == "install":
        release = not build.debug
        if build.path is None:
            if build.positional or build.packages:
                return None  # a registry crate: not compiled from this repository
            raise _Refused("`cargo install` names neither a crate nor `--path`")
        target = _inside(
            posixpath.normpath(posixpath.join(cwd, _plain_directory(build.path, "`--path`")))
        )
        return release, _workspace_of(repo_root, target)[0], {_package_name(repo_root, target)}
    release = build.release or build.profile not in (None, "dev", "test", "bench")
    root, nearest = _workspace_of(repo_root, cwd)
    if root != "rust":
        return release, root, set()
    if build.packages:
        chosen = set(build.packages)
    elif build.named_target and not build.workspace:
        raise _Refused(
            "it names a target (`--bin`, `--lib`...) and no package, so which crates it compiles "
            "is not read; name them with `-p`"
        )
    elif build.workspace or "package" not in (nearest or {}):
        chosen = set(members)
    else:
        chosen = {_package_name(repo_root, cwd)}
    return release, root, chosen - set(build.exclude)


def _steps(doc: dict[str, Any]) -> list[tuple[str, dict[str, Any], str, Any]]:
    """``(label, step, directory, shell)`` of every step of a workflow: the directory it runs in
    and the shell it names, each from the step, else the job's ``defaults.run``, else the workflow's.
    """
    out = []
    workflow_run = _table(_table(doc.get("defaults")).get("run"))
    for job_name, job in sorted(_table(doc.get("jobs")).items(), key=lambda kv: str(kv[0])):
        job = _table(job)
        job_run = _table(_table(job.get("defaults")).get("run"))
        steps = job.get("steps")
        for index, step in enumerate(steps if isinstance(steps, list) else []):
            if not isinstance(step, dict):
                continue
            name = step.get("name") or step.get("uses") or "unnamed"
            label = f"job '{job_name}' step {index + 1} ({name})"
            inherited = {**workflow_run, **job_run}
            directory = step.get("working-directory", inherited.get("working-directory", "."))
            out.append((label, step, directory, step.get("shell", inherited.get("shell"))))
    return out


def _shell_problem(script: str, shell: Any) -> str | None:
    """Why a script that mentions cargo is not read: it names a shell that is not bash or sh, or it
    has a continuation line and names none (the default shell of a Windows runner is PowerShell,
    which does not continue a line with a backslash)."""
    if not re.search(r"\bcargo\b", script):
        return None
    name = str(shell).split()[0] if shell else None
    if name is not None and name not in ("bash", "sh"):
        return (
            f"the step runs cargo under `shell: {shell}`, which is not read: only bash and sh "
            f"are; name `shell: bash`"
        )
    if name is None and re.search(r"\\\r?\n", script):
        return (
            "the step has a line continued with a backslash and sets no `shell`, so on a Windows "
            "runner PowerShell would run it and not read the continuation as bash does; name "
            "`shell: bash`"
        )
    return None


def cargo_builds(
    workflows: dict[str, str], repo_root: Path, members: list[str], other_workspaces: list[str]
) -> tuple[dict[str, list[str]], set[str], list[str]]:
    """Read every ``cargo`` command of the workflows.

    Returns the packages compiled with a release profile in the ``rust/`` workspace (each with the
    commands that compile it), the other workspaces named in ``other_workspaces`` that a build
    reaches, and a problem for every command that is refused."""
    built: dict[str, list[str]] = {}
    reached: set[str] = set()
    problems: list[str] = []
    for file in sorted(workflows):
        try:
            doc = yaml.load(workflows[file], Loader=_UniqueKeys)
        except yaml.YAMLError as exc:
            problems.append(f"{file} is not valid YAML, so its cargo commands are not read: {exc}")
            continue
        if not isinstance(doc, dict):
            problems.append(f"{file} is not a mapping, so its cargo commands are not read")
            continue
        for label, step, directory, shell in _steps(doc):
            where = f"{file}: {label}"
            uses = step.get("uses")
            if isinstance(uses, str) and "cargo" in uses.lower():
                problems.append(
                    f"{where}: runs the action `{uses}`, which runs cargo: that is not read"
                )
            script = step.get("run")
            if not isinstance(script, str):
                continue
            commands, moved = _cargo_commands(script)
            unread = _shell_problem(script, shell)
            if unread:
                problems.append(f"{where}: {unread}")
                continue
            for args in commands:
                text = "cargo " + " ".join(args)
                try:
                    cwd = _plain_directory(directory, "`working-directory`")
                    verdict = _judge(args, cwd, repo_root, members, moved)
                except _Refused as why:
                    problems.append(
                        f"{where}: `{text}` is a cargo command the gate does not read ({why}). It may "
                        f"compile code into the shipped binary; write it as `cargo build --release -p "
                        f"<crate>` in the `rust` directory, or set it aside in "
                        f"core/gates/kernel_workflow.py if it is not a build"
                    )
                    continue
                if verdict is None:
                    continue
                release, root, packages = verdict
                if root == "rust":
                    if release:
                        for package in packages:
                            built.setdefault(package, []).append(where)
                elif root in other_workspaces:
                    reached.add(root)
                else:
                    problems.append(
                        f"{where}: `{text}` builds in the cargo workspace `{root}`, which is not rust/ "
                        f"and which `other_workspaces` of the policy does not name"
                    )
    return built, reached, problems
