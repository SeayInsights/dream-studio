"""What the Rust workflow must do for the kernel crates, read from parsed YAML and pinned text.

The kernel dependency policy (``core.gates.kernel_dependencies``) is only as strong as the CI job
that runs it and builds the kernel crates from the lock with the network off. The first reader of
this file parsed the shell of every ``run`` script (a tokenizer, comment stripping, continuation
joining, here-documents...) and each round of review found one more way a script can say
something the tokenizer reads differently. This one does not read shell at all:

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
import re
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
