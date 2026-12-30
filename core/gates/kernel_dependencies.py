"""Kernel dependency policy: a kernel crate may depend only on the third-party crates it declares.

``canonical/policies/kernel-dependencies.yaml`` lists, for each kernel crate of
``docs/architecture/kernel-language-split.md``, every third-party crate it may depend on,
transitively, each pinned as ``name@version``. This gate recomputes that set from cargo and fails
in each of these cases, and says which:

* a crate in the real closure that is not on the list (a dependency was added, or an existing
  one pulled in something new);
* a crate on the list that the closure no longer contains (the list must not rot, or it stops
  meaning "this is what the kernel needs");
* a crate whose version differs from the pin (``cargo update --precise`` is a dependency change);
* a crate that does not come from the crates.io registry (a path or git substitute under the name
  of a registry crate), or a crate named like a workspace member that is not the one in ``rust/``;
* a direct dependency with no reason, or an empty one.

The closure is what ``cargo tree --locked -p <crate> -e normal,build --target <triple>`` prints,
for each triple in the policy's ``targets`` (the platforms the binary is built and tested on, tied
to the matrix of ``.github/workflows/rust.yml`` by a test), joined: what the crate needs to build
and run on a shipped platform, with the features that crate alone asks for. ``--target all`` was
used first and rejected: it adds the crates only a WebAssembly target needs (``tokio``,
``wasm-bindgen``) to a binary that is never built for one. ``cargo metadata`` was tried before
that and rejected: it resolves features across the whole workspace, so a glue crate's feature
choice would put ``futures-util`` on ``ds-store``'s list. Dev-dependencies are test-only, never
shipped, and are not counted.

Direct dependencies carry a reason in the policy, and a kernel crate may depend only on the
workspace crates the policy names, so a kernel crate cannot start linking glue (``ds-cli``,
``ds-doors``...) without the policy changing in the same review.

Part of a crate: Cargo has no per-module dependencies, so the egress and sandbox code in
``ds-native`` (``contain`` and ``egress``) cannot have its own closure. The policy records the
whole of ``ds-native`` as kernel-adjacent with its current closure as the allow-list, and
separately holds those modules to the few crates they name today: the source scan
(``core.gates.rust_source_scan``) fails when any file of them starts using another one, and when
a source file of the crate is in neither a kernel module nor a glue module the policy names.

Every kernel source file also declares, in the policy, which of ``std::fs``, ``std::net``,
``std::process`` and ``unsafe`` it uses; the scan fails on one it does not declare and on a
declaration it no longer needs. A syntactic scan cannot see every effect: what it leaves out is
listed under ``not_covered`` in the policy and in the document.

Usage::

    python -m core.gates.kernel_dependencies            # check; exit 1 on a violation
    python -m core.gates.kernel_dependencies --observed # print the closures cargo reports now
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

from core.gates import rust_source_scan as scan

REPO_ROOT = Path(__file__).resolve().parents[2]
POLICY = Path("canonical/policies/kernel-dependencies.yaml")
POLICY_NAME = POLICY.as_posix()  # what a message says: one spelling on every platform

# One line of ``cargo tree --prefix depth --format "{p}"``: depth, name, version, then what
# follows: nothing for a crates.io crate, ``(source)`` for any other, and the markers ``(*)``
# (already printed above) and ``(proc-macro)``.
_TREE_LINE = re.compile(r"^(\d+)(\S+) v(\S+)(.*)$")
_TREE_MARKERS = ("(*)", "(proc-macro)")
_PIN = re.compile(r"^([A-Za-z0-9_.-]+)@(\S+)$")


class PolicyError(Exception):
    """The policy file or the cargo output cannot be used; the check cannot give an answer."""


def find_cargo() -> str | None:
    found = shutil.which("cargo")
    if found:
        return found
    candidate = Path.home() / ".cargo" / "bin" / ("cargo.exe" if os.name == "nt" else "cargo")
    return str(candidate) if candidate.is_file() else None


def load_policy(repo_root: Path = REPO_ROOT) -> dict[str, Any]:
    path = repo_root / POLICY
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise PolicyError(f"cannot read {POLICY_NAME}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("crates"), dict) or not data["crates"]:
        raise PolicyError(f"{POLICY_NAME} has no 'crates' table")
    targets = data.get("targets")
    if not isinstance(targets, list) or not targets or not all(isinstance(t, str) for t in targets):
        raise PolicyError(
            f"{POLICY_NAME} has no 'targets' list of the platforms the binary ships on"
        )
    return data


_LOCK_STALE = re.compile(r"lock file.*(needs to be updated|cannot be updated)|--locked was passed")


def _cargo(cargo: str, rust_dir: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    done = subprocess.run(
        [cargo, *args],
        cwd=rust_dir,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if done.returncode != 0:
        if "--locked" in args and _LOCK_STALE.search(done.stderr):
            raise PolicyError(
                "rust/Cargo.lock is out of date with the manifests (cargo was run with "
                "--locked, which forbids updating it): a Cargo.toml changed a dependency "
                "without the matching Cargo.lock change. Commit the updated lock and put the "
                "new crates on the allow-list."
            )
        tail = "\n".join(done.stderr.strip().splitlines()[-12:])
        raise PolicyError(f"`cargo {' '.join(args)}` failed:\n{tail}")
    return done.stdout


def workspace_members(cargo: str, rust_dir: Path) -> dict[str, Path]:
    """Name and directory of each crate of the workspace."""
    out = _cargo(cargo, rust_dir, "metadata", "--no-deps", "--format-version", "1")
    return {
        p["name"]: Path(p["manifest_path"]).parent.resolve() for p in json.loads(out)["packages"]
    }


def _tree_source(rest: str) -> str:
    """The ``(source)`` of a tree line without its markers; empty for a crates.io crate."""
    rest = rest.strip()
    stripped = True
    while stripped:
        stripped = False
        for marker in _TREE_MARKERS:
            if rest.endswith(marker):
                rest, stripped = rest[: -len(marker)].rstrip(), True
    return rest[1:-1] if rest.startswith("(") and rest.endswith(")") else rest


def parse_tree(output: str, members: dict[str, Path]) -> dict[str, Any]:
    """Split ``cargo tree --prefix depth`` output into direct and transitive dependencies.

    Returns the names one level below the root (``direct_third_party``, ``direct_workspace``),
    every third-party name anywhere below it (``third_party``), the versions each name appears
    at (``versions``) and the sources of the ones that are not from the crates.io registry
    (``sources``). A workspace crate is told apart by name *and* directory: a crate of the same
    name from anywhere else is third-party, and is reported because its source is a path."""
    direct_third, direct_ws, third = set(), set(), set()
    versions: dict[str, set[str]] = {}
    sources: dict[str, set[str]] = {}
    for line in output.splitlines():
        m = _TREE_LINE.match(line)
        if not m:
            continue
        depth, name, version = int(m.group(1)), m.group(2), m.group(3)
        if depth == 0:
            continue
        source = _tree_source(m.group(4))
        if name in members and source and Path(source).resolve() == members[name]:
            if depth == 1:
                direct_ws.add(name)
            continue
        third.add(name)
        versions.setdefault(name, set()).add(version)
        if source:
            sources.setdefault(name, set()).add(source)
        if depth == 1:
            direct_third.add(name)
    return {
        "direct_third_party": direct_third,
        "direct_workspace": direct_ws,
        "third_party": third,
        "versions": versions,
        "sources": sources,
    }


def _join(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """The union of closures computed for several targets."""
    joined: dict[str, Any] = {
        "direct_third_party": set(),
        "direct_workspace": set(),
        "third_party": set(),
        "versions": {},
        "sources": {},
    }
    for part in parts:
        for key in ("direct_third_party", "direct_workspace", "third_party"):
            joined[key] |= part[key]
        for key in ("versions", "sources"):
            for name, values in part[key].items():
                joined[key].setdefault(name, set()).update(values)
    return joined


def observe(
    crates: list[str],
    rust_dir: Path,
    cargo: str,
    targets: list[str],
    locked: bool = True,
) -> dict[str, dict[str, Any]]:
    members = workspace_members(cargo, rust_dir)
    seen: dict[str, dict[str, Any]] = {}
    for crate in crates:
        if crate not in members:
            raise PolicyError(f"the policy names '{crate}', which is not a crate of rust/")
        parts = []
        for target in targets:
            args = ["tree", "-p", crate, "-e", "normal,build", "--target", target]
            args += ["--prefix", "depth", "--format", "{p}"]
            if locked:
                args.append("--locked")
            parts.append(parse_tree(_cargo(cargo, rust_dir, *args), members))
        seen[crate] = _join(parts)
    return seen


def parse_pins(entry: dict[str, Any]) -> tuple[dict[str, set[str]], list[str]]:
    """The allow-list of one crate as ``{name: {versions}}``, and what is wrong with its entries."""
    pins: dict[str, set[str]] = {}
    bad: list[str] = []
    for item in entry.get("allow") or []:
        m = _PIN.match(item) if isinstance(item, str) else None
        if m is None:
            bad.append(str(item))
        else:
            pins.setdefault(m.group(1), set()).add(m.group(2))
    return pins, bad


def _versions(values: set[str]) -> str:
    return ", ".join(sorted(values))


def evaluate(
    policy: dict[str, Any],
    observed: dict[str, dict[str, Any]],
    source_problems: list[str] | None = None,
) -> list[str]:
    """Every way ``observed`` differs from ``policy``, one sentence each. Empty means it holds."""
    problems: list[str] = []
    for crate, entry in sorted(policy["crates"].items()):
        seen = observed.get(crate)
        if seen is None:
            problems.append(f"{crate}: the policy names it but no closure was computed for it")
            continue
        pins, bad = parse_pins(entry)
        for item in bad:
            problems.append(
                f"{crate}: the allow-list entry {item!r} is not `name@version` (the version "
                f"is part of what is admitted)"
            )
        allow = set(pins)
        direct = entry.get("direct") or {}
        workspace = set(entry.get("workspace") or [])
        for dep in sorted(seen["third_party"] - allow):
            problems.append(
                f"{crate}: depends on '{dep}' {_versions(seen['versions'][dep])}, which is not "
                f"on its allow-list in {POLICY_NAME}"
            )
        for dep in sorted(allow - seen["third_party"]):
            problems.append(
                f"{crate}: the allow-list names '{dep}', which it no longer depends on; remove it"
            )
        for dep in sorted(allow & seen["third_party"]):
            if seen["versions"][dep] != pins[dep]:
                problems.append(
                    f"{crate}: '{dep}' is at version {_versions(seen['versions'][dep])} in the "
                    f"closure but the policy pins {_versions(pins[dep])}; a version change is "
                    f"a dependency change, so update the pin in the same review"
                )
        for dep, found in sorted(seen["sources"].items()):
            problems.append(
                f"{crate}: '{dep}' does not come from the crates.io registry but from "
                f"{', '.join(sorted(found))}; only registry crates may be admitted"
            )
        for dep in sorted(seen["direct_third_party"] - set(direct)):
            problems.append(
                f"{crate}: direct dependency '{dep}' has no stated reason in {POLICY_NAME}"
            )
        for dep, reason in sorted(direct.items()):
            if not isinstance(reason, str) or not reason.strip():
                problems.append(
                    f"{crate}: direct dependency '{dep}' has an empty reason in {POLICY_NAME}; "
                    f"say what it is for"
                )
        for dep in sorted(set(direct) - seen["direct_third_party"]):
            problems.append(
                f"{crate}: the policy lists '{dep}' as direct, but it is not; remove it"
            )
        for dep in sorted(set(direct) - allow):
            problems.append(f"{crate}: direct dependency '{dep}' is missing from its allow-list")
        for dep in sorted(seen["direct_workspace"] - workspace):
            problems.append(
                f"{crate}: depends on the workspace crate '{dep}', which the policy does not allow"
            )
        for dep in sorted(workspace - seen["direct_workspace"]):
            problems.append(
                f"{crate}: the policy allows the workspace crate '{dep}', which it no longer uses"
            )
    for crate in sorted(set(observed) - set(policy["crates"])):
        problems.append(f"{crate}: observed but not in the policy")
    return problems + list(source_problems or [])


# --- the source of the kernel modules -------------------------------------------------------


def _under(rel: Path, name: str) -> bool:
    """Is ``rel`` (relative to ``src/``) the file ``<name>.rs`` or inside the directory ``<name>``?"""
    return rel == Path(f"{name}.rs") or rel.parts[0] == name


def kernel_sources(rust_dir: Path, crate: str, entry: dict[str, Any]):
    """The source files of ``crate`` that are kernel code, and what is wrong with the split.

    A crate whose whole role is ``kernel`` is all kernel (its ``#[cfg(test)]`` code aside). For
    ``kernel-adjacent`` crates ``kernel_modules`` names the modules that are kernel (``modules``)
    and the ones that are not (``glue``); ``lib.rs`` is scanned, and a file in none of them is a
    problem, so a new module cannot arrive unclassified and unscanned."""
    crate_dir = rust_dir / crate
    src = crate_dir / "src"
    files = scan.source_files(crate_dir)
    if not files:
        raise PolicyError(f"{crate}: has no source files under src/")
    problems: list[str] = []
    skipped: set[Path] = set()
    for f in files:
        _, names = scan.read_code(f)
        skipped |= scan.external_test_files(f, names)
    files = [f for f in files if f not in skipped]
    modules = entry.get("kernel_modules")
    if not modules:
        return files, problems
    kernel, glue = list(modules.get("modules") or []), list(modules.get("glue") or [])
    for name in kernel + glue:
        if not (src / f"{name}.rs").is_file() and not (src / name).is_dir():
            raise PolicyError(f"{crate}: module '{name}' has neither src/{name}.rs nor src/{name}/")
    chosen: list[Path] = []
    for f in files:
        rel = f.relative_to(src)
        if rel == Path("lib.rs") or any(_under(rel, n) for n in kernel):
            chosen.append(f)
        elif not any(_under(rel, n) for n in glue):
            problems.append(
                f"{crate}: src/{rel.as_posix()} is in neither a kernel module nor a glue module "
                f"of {POLICY_NAME}; say which, so it is scanned or knowingly left out"
            )
    return chosen, problems


def module_violations(rust_dir: Path, crate: str, entry: dict[str, Any], crate_deps: set[str]):
    """Crates the kernel modules of ``crate`` name in their source beyond the ones declared.

    ``crate_deps`` is every direct third-party dependency of the whole crate; a kernel file that
    names one of them (``name::``, ``use name``, ``use {name}``, ``extern crate name``) while it
    is not in the module allow-list is reported as ``(file, dependency)``, the file relative to
    the crate."""
    allowed = set((entry.get("kernel_modules") or {}).get("allow") or [])
    files, _ = kernel_sources(rust_dir, crate, entry)
    found: list[tuple[str, str]] = []
    for f in files:
        code, _ = scan.read_code(f)
        for dep in sorted(scan.crate_names_used(code, crate_deps - allowed)):
            found.append((f.relative_to(rust_dir / crate).as_posix(), dep))
    return found


def capability_problems(rust_dir: Path, crate: str, entry: dict[str, Any]) -> list[str]:
    """Each kernel file's use of ``fs``, ``net``, ``process`` and ``unsafe`` against its declaration
    in the crate's ``capabilities`` (a file not listed declares none)."""
    crate_dir = rust_dir / crate
    files, _ = kernel_sources(rust_dir, crate, entry)
    scanned = {f.relative_to(crate_dir).as_posix(): f for f in files}
    declared = entry.get("capabilities") or {}
    problems: list[str] = []
    for path in sorted(set(declared) - set(scanned)):
        problems.append(f"{crate}: capabilities names {path}, which is not a kernel source file")
    for path, f in sorted(scanned.items()):
        code, _ = scan.read_code(f)
        used = scan.capabilities_used(code)
        want = set(declared.get(path) or [])
        for cap in sorted(want - set(scan.CAPABILITIES)):
            problems.append(f"{crate}: {path} declares '{cap}', which is not one of the four")
        for cap in sorted(used - want):
            problems.append(
                f"{crate}: kernel file {path} uses {cap}, which {POLICY_NAME} does not declare for it"
            )
        for cap in sorted((want & set(scan.CAPABILITIES)) - used):
            problems.append(
                f"{crate}: {path} declares {cap} but no longer uses it; remove it from capabilities"
            )
    return problems


# --- the CI workflow ---------------------------------------------------------------------------

WORKFLOW = Path(".github/workflows/rust.yml")
WORKFLOW_NAME = WORKFLOW.as_posix()

_ALWAYS = {"true", "success()", "always()"}
_SEPARATORS = {"&&", "||", ";", "|", "&", ";;"}
_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_]\w*=")


def _runs_always(condition: Any) -> bool:
    """Does ``if:`` let the step or job run whenever the workflow reaches it?"""
    if condition is None or condition is True:
        return True
    if isinstance(condition, str):
        text = condition.strip()
        if text.startswith("${{") and text.endswith("}}"):
            text = text[3:-2].strip()
        return text.lower() in _ALWAYS
    return False


def _switched_off(node: dict[str, Any], what: str) -> str | None:
    """Why a job or step does not reliably run and fail the workflow, or None if it does."""
    if not _runs_always(node.get("if")):
        return f"{what} has `if: {node.get('if')}`"
    if str(node.get("continue-on-error")).lower() == "true":
        return f"{what} has `continue-on-error: true`"
    return None


def _commands(run: str) -> list[list[str]]:
    """The simple commands of a shell script that run and whose failure ends the step.

    A comment, an ``echo`` of a command, a command inside ``if ...; then`` and a command on either
    side of ``||`` are not that, so they are left out. Line continuations are joined."""
    found: list[list[str]] = []
    for line in run.replace("\\\n", " ").splitlines():
        lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        try:
            tokens = list(lexer)
        except ValueError:
            continue
        segment: list[str] = []
        segments: list[tuple[list[str], str, str]] = []
        before = ""
        for tok in tokens + [";"]:
            if tok in _SEPARATORS:
                segments.append((segment, before, tok))
                segment, before = [], tok
            else:
                segment.append(tok)
        for words, prev, nxt in segments:
            if prev == "||" or nxt == "||":
                continue
            while words and _ENV_ASSIGNMENT.match(words[0]):
                words = words[1:]
            if words:
                found.append(words)
    return found


def _flags(words: list[str]) -> set[str]:
    return {w.split("=", 1)[0] for w in words if w.startswith("-")}


def _packages(words: list[str]) -> set[str]:
    out = set()
    for i, w in enumerate(words):
        if w in ("-p", "--package") and i + 1 < len(words):
            out.add(words[i + 1])
        elif w.startswith("--package="):
            out.add(w.split("=", 1)[1])
    return out


def _cargo_command(words: list[str], sub: str) -> bool:
    if not words or Path(words[0]).stem != "cargo":
        return False
    rest = [w for w in words[1:] if not w.startswith("+") and not w.startswith("-")]
    return bool(rest) and rest[0] == sub


def _policy_command(words: list[str]) -> bool:
    if not words or Path(words[0]).stem not in ("python", "python3", "py"):
        return False
    return any(
        a == "-m" and b == "core.gates.kernel_dependencies" for a, b in zip(words, words[1:])
    )


def _job_missing(job: dict[str, Any], crates: list[str]) -> list[str]:
    """What this job lacks, one phrase each; empty when it does what the policy needs."""
    steps = [s for s in job.get("steps") or [] if isinstance(s, dict)]
    job_off = _switched_off(job, "the job")
    fetches, builds, policies = [], [], []  # (position, reason it is off or None, words)
    for index, step in enumerate(steps):
        off = job_off or _switched_off(step, f"step {index + 1}")
        for line, words in enumerate(_commands(str(step.get("run") or ""))):
            pos = (index, line)
            if _cargo_command(words, "fetch") and "--locked" in _flags(words):
                fetches.append((pos, off, words))
            elif _cargo_command(words, "build"):
                builds.append((pos, off, words))
            elif _policy_command(words):
                policies.append((pos, off, words))
    missing: list[str] = []

    def absent(live: list, what: str, disabled: list) -> bool:
        if live:
            return False
        why = f" (one is there, but {disabled[0][1]})" if disabled else ""
        missing.append(f"no step runs {what}{why}")
        return True

    live_fetch = [x for x in fetches if x[1] is None]
    absent(live_fetch, "`cargo fetch --locked`", [x for x in fetches if x[1]])
    absent(
        [x for x in policies if x[1] is None],
        "`python -m core.gates.kernel_dependencies`",
        [x for x in policies if x[1]],
    )
    live_builds = [x for x in builds if x[1] is None]
    full = []
    for pos, _, words in live_builds:
        flags, pkgs = _flags(words), _packages(words)
        gaps = [f"`{f}`" for f in ("--frozen", "--offline") if f not in flags]
        gaps += [f"`-p {c}`" for c in crates if c not in pkgs]
        if not gaps:
            full.append(pos)
        elif len(live_builds) == 1:
            missing.append(f"the `cargo build` step lacks {', '.join(gaps)}")
    if not full and not live_builds:
        off = [x for x in builds if x[1]]
        why = f" (one is there, but {off[0][1]})" if off else ""
        missing.append(f"no step runs `cargo build --frozen --offline` for the kernel crates{why}")
    elif not full and len(live_builds) > 1:
        missing.append(
            "no single `cargo build` step has --frozen, --offline and -p for every crate"
        )
    if full and live_fetch and min(p for p, _, _ in live_fetch) > min(full):
        missing.append("`cargo fetch --locked` runs after the kernel build, not before it")
    return missing


def workflow_problems(workflow_text: str, crates: list[str]) -> list[str]:
    """What the Rust workflow must do for the kernel crates, and does not.

    Vendoring the kernel closure is not proportionate (see the architecture document), so the
    verifiable part is: the lock is fetched once, every kernel crate is built with ``--frozen``
    (the lock may not change) and ``--offline`` (no network), and this policy runs in the same
    job. Checked per job, in step order, on commands that run: a commented-out line, a step with
    ``if: false`` or ``continue-on-error``, and a command guarded by ``|| true`` do not count. The
    problem names the job that came closest and what it lacks."""
    try:
        jobs = (yaml.safe_load(workflow_text) or {}).get("jobs") or {}
    except yaml.YAMLError as exc:
        return [f"{WORKFLOW_NAME} is not valid YAML: {exc}"]
    best: tuple[int, str, list[str]] | None = None
    for name, job in sorted(jobs.items()):
        missing = _job_missing(job, crates)
        if not missing:
            return []
        if best is None or len(missing) < best[0]:
            best = (len(missing), name, missing)
    if best is None:
        return [
            f"{WORKFLOW_NAME} has no jobs, so nothing builds the kernel crates frozen and offline"
        ]
    return [
        f"{WORKFLOW_NAME}: job '{best[1]}' must run `cargo fetch --locked`, then `cargo build --frozen "
        f"--offline` with -p for each of {', '.join(crates)}, and "
        f"`python -m core.gates.kernel_dependencies`, as steps that always run; it does not: "
        + "; ".join(best[2])
    ]


def check(repo_root: Path = REPO_ROOT, rust_dir: Path | None = None, locked: bool = True):
    """Run the whole check; return the list of problems (empty means the policy holds)."""
    rust = rust_dir or repo_root / "rust"
    policy = load_policy(repo_root)
    cargo = find_cargo()
    if cargo is None:
        raise PolicyError(
            "cargo is not installed, so the kernel dependency policy cannot be checked "
            "(a gate that cannot run is not a pass)"
        )
    observed = observe(sorted(policy["crates"]), rust, cargo, policy["targets"], locked=locked)
    source: list[str] = []
    for crate, entry in sorted(policy["crates"].items()):
        _, split = kernel_sources(rust, crate, entry)
        source += split
        if entry.get("kernel_modules"):
            for path, dep in module_violations(
                rust, crate, entry, observed[crate]["direct_third_party"]
            ):
                source.append(
                    f"{crate}: kernel module {path} uses '{dep}', which is not in its module "
                    f"allow-list"
                )
        source += capability_problems(rust, crate, entry)
    workflow = repo_root / WORKFLOW
    flow = (
        workflow_problems(workflow.read_text(encoding="utf-8"), sorted(policy["crates"]))
        if workflow.is_file()
        else [f"{WORKFLOW_NAME} does not exist"]
    )
    return evaluate(policy, observed, source) + flow


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--observed", action="store_true", help="print the closures cargo reports")
    ap.add_argument("--rust-dir", type=Path, default=REPO_ROOT / "rust")
    args = ap.parse_args(argv)
    try:
        if args.observed:
            policy = load_policy()
            cargo = find_cargo()
            if cargo is None:
                raise PolicyError("cargo is not installed")
            seen = observe(sorted(policy["crates"]), args.rust_dir, cargo, policy["targets"])
            report = {}
            for crate, s in sorted(seen.items()):
                report[crate] = {
                    "direct_third_party": sorted(s["direct_third_party"]),
                    "direct_workspace": sorted(s["direct_workspace"]),
                    "third_party": sorted(
                        f"{n}@{v}" for n in s["third_party"] for v in s["versions"][n]
                    ),
                }
            print(json.dumps(report, indent=2))
            return 0
        problems = check(rust_dir=args.rust_dir)
    except PolicyError as exc:
        print(f"kernel-dependencies: {exc}", file=sys.stderr)
        return 1
    for p in problems:
        print(f"kernel-dependencies: {p}", file=sys.stderr)
    if problems:
        print(
            f"kernel-dependencies: {len(problems)} problem(s). Admitting a dependency is a review "
            "decision: see 'Admitting a dependency' in docs/architecture/kernel-language-split.md.",
            file=sys.stderr,
        )
        return 1
    print("kernel-dependencies: every kernel crate is within its allow-list.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
