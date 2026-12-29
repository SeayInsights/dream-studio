"""Kernel dependency policy: a kernel crate may depend only on the third-party crates it declares.

``canonical/policies/kernel-dependencies.yaml`` lists, for each kernel crate of
``docs/architecture/kernel-language-split.md``, every third-party crate it may depend on,
transitively. This gate recomputes that set from cargo and fails in both directions:

* a crate in the real closure that is not on the list (a dependency was added, or an existing
  one pulled in something new), and
* a crate on the list that the closure no longer contains (the list must not rot, or it stops
  meaning "this is what the kernel needs").

The closure is what ``cargo tree --locked -p <crate> -e normal,build --target all`` prints:
what the crate needs to build and run, on every platform, with the features that crate alone
asks for. ``cargo metadata`` was tried first and rejected: it resolves features across the whole
workspace, so a glue crate's feature choice would put ``futures-util`` and ``wasm-bindgen`` on
``ds-store``'s list. Dev-dependencies are test-only, never shipped, and are not counted.

Direct dependencies carry a reason in the policy, and a kernel crate may depend only on the
workspace crates the policy names, so a kernel crate cannot start linking glue (``ds-cli``,
``ds-doors``...) without the policy changing in the same review.

Part of a crate: Cargo has no per-module dependencies, so the egress and sandbox code in
``ds-native`` (``contain`` and ``egress``) cannot have its own closure. The policy records the
whole of ``ds-native`` as kernel-adjacent with its current closure as the allow-list, and
separately holds those modules to the few crates they name today: the source scan fails when
they start using another one.

Usage::

    python -m core.gates.kernel_dependencies            # check; exit 1 on a violation
    python -m core.gates.kernel_dependencies --observed # print the closures cargo reports now
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
POLICY = Path("canonical/policies/kernel-dependencies.yaml")

# One line of ``cargo tree --prefix depth --format "{p}"``: depth, name, version.
_TREE_LINE = re.compile(r"^(\d+)(\S+) v(\S+)")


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
        raise PolicyError(f"cannot read {POLICY}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("crates"), dict) or not data["crates"]:
        raise PolicyError(f"{POLICY} has no 'crates' table")
    return data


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
        tail = "\n".join(done.stderr.strip().splitlines()[-12:])
        raise PolicyError(f"`cargo {' '.join(args)}` failed:\n{tail}")
    return done.stdout


def workspace_members(cargo: str, rust_dir: Path) -> set[str]:
    out = _cargo(cargo, rust_dir, "metadata", "--no-deps", "--format-version", "1")
    return {p["name"] for p in json.loads(out)["packages"]}


def parse_tree(output: str, members: set[str]) -> dict[str, set[str]]:
    """Split ``cargo tree --prefix depth`` output into direct and transitive dependencies.

    Returns ``{"direct_third_party", "direct_workspace", "third_party"}``: the names one level
    below the root, and every third-party name anywhere below it. Workspace crates are told
    apart by name, not by path, so a Windows path in the output cannot confuse the parse."""
    direct_third, direct_ws, third = set(), set(), set()
    for line in output.splitlines():
        m = _TREE_LINE.match(line)
        if not m:
            continue
        depth, name = int(m.group(1)), m.group(2)
        if depth == 0:
            continue
        if name in members:
            if depth == 1:
                direct_ws.add(name)
            continue
        third.add(name)
        if depth == 1:
            direct_third.add(name)
    return {"direct_third_party": direct_third, "direct_workspace": direct_ws, "third_party": third}


def observe(
    crates: list[str], rust_dir: Path, cargo: str, locked: bool = True
) -> dict[str, dict[str, set[str]]]:
    members = workspace_members(cargo, rust_dir)
    seen: dict[str, dict[str, set[str]]] = {}
    for crate in crates:
        if crate not in members:
            raise PolicyError(f"the policy names '{crate}', which is not a crate of rust/")
        args = ["tree", "-p", crate, "-e", "normal,build", "--target", "all"]
        args += ["--prefix", "depth", "--format", "{p}"]
        if locked:
            args.append("--locked")
        seen[crate] = parse_tree(_cargo(cargo, rust_dir, *args), members)
    return seen


_LINE_COMMENT = re.compile(r"//[^\n]*")


def module_violations(rust_dir: Path, crate: str, entry: dict[str, Any], crate_deps: set[str]):
    """Crates the kernel modules of ``crate`` name in their source beyond the ones declared.

    ``crate_deps`` is every direct third-party dependency of the whole crate; a module that
    names one of them (``name::`` or ``use name``) while it is not in the module allow-list
    is reported as ``(file, dependency)``."""
    modules = entry.get("kernel_modules") or {}
    allowed = set(modules.get("allow") or [])
    found: list[tuple[str, str]] = []
    for rel in modules.get("paths") or []:
        target = rust_dir / crate / rel
        files = sorted(target.rglob("*.rs")) if target.is_dir() else [target]
        if not files or not all(f.is_file() for f in files):
            raise PolicyError(f"{crate}: kernel module path '{rel}' does not exist")
        for f in files:
            text = _LINE_COMMENT.sub("", f.read_text(encoding="utf-8"))
            for dep in sorted(crate_deps - allowed):
                ident = dep.replace("-", "_")
                if re.search(rf"\b{ident}\s*::|\buse\s+{ident}\b", text):
                    found.append((f.relative_to(rust_dir).as_posix(), dep))
    return found


def evaluate(
    policy: dict[str, Any],
    observed: dict[str, dict[str, set[str]]],
    module_hits: list[tuple[str, str, str]] | None = None,
) -> list[str]:
    """Every way ``observed`` differs from ``policy``, one sentence each. Empty means it holds."""
    problems: list[str] = []
    for crate, entry in sorted(policy["crates"].items()):
        seen = observed.get(crate)
        if seen is None:
            problems.append(f"{crate}: the policy names it but no closure was computed for it")
            continue
        allow = set(entry.get("allow") or [])
        direct = set(entry.get("direct") or {})
        workspace = set(entry.get("workspace") or [])
        for dep in sorted(seen["third_party"] - allow):
            problems.append(
                f"{crate}: depends on '{dep}', which is not on its allow-list in {POLICY}"
            )
        for dep in sorted(allow - seen["third_party"]):
            problems.append(
                f"{crate}: the allow-list names '{dep}', which it no longer depends on; remove it"
            )
        for dep in sorted(seen["direct_third_party"] - direct):
            problems.append(f"{crate}: direct dependency '{dep}' has no stated reason in {POLICY}")
        for dep in sorted(direct - seen["direct_third_party"]):
            problems.append(
                f"{crate}: the policy lists '{dep}' as direct, but it is not; remove it"
            )
        for dep in sorted(direct - allow):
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
    for crate, path, dep in module_hits or []:
        problems.append(
            f"{crate}: kernel module {path} uses '{dep}', which is not in its module allow-list"
        )
    return problems


WORKFLOW = Path(".github/workflows/rust.yml")


def workflow_problems(workflow_text: str, crates: list[str]) -> list[str]:
    """What the Rust workflow must do for the kernel crates, and does not.

    Vendoring the kernel closure is not proportionate (see the architecture document), so the
    verifiable part is: the lock is fetched once, every kernel crate is built with ``--frozen``
    (the lock may not change) and ``--offline`` (no network), and this policy runs in the same
    job. Checked per job, in step order, so a fetch in another job does not count."""
    try:
        jobs = (yaml.safe_load(workflow_text) or {}).get("jobs") or {}
    except yaml.YAMLError as exc:
        return [f"{WORKFLOW} is not valid YAML: {exc}"]
    for job in jobs.values():
        runs = [str(step.get("run") or "") for step in job.get("steps") or []]
        fetch = [i for i, r in enumerate(runs) if re.search(r"\bcargo fetch\b.*--locked", r)]
        builds = [
            i
            for i, r in enumerate(runs)
            for line in r.splitlines()
            if re.search(r"\bcargo build\b", line)
            and "--frozen" in line
            and "--offline" in line
            and all(re.search(rf"-p {re.escape(c)}(\s|$)", line) for c in crates)
        ]
        policy = [i for i, r in enumerate(runs) if "core.gates.kernel_dependencies" in r]
        if builds and policy and fetch and min(fetch) < min(builds):
            return []
    return [
        f"{WORKFLOW}: no job runs `cargo fetch --locked`, then `cargo build --frozen --offline` "
        f"with -p for each of {', '.join(crates)}, and `python -m core.gates.kernel_dependencies`"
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
    observed = observe(sorted(policy["crates"]), rust, cargo, locked=locked)
    hits = []
    for crate, entry in sorted(policy["crates"].items()):
        if entry.get("kernel_modules"):
            for path, dep in module_violations(
                rust, crate, entry, observed[crate]["direct_third_party"]
            ):
                hits.append((crate, path, dep))
    workflow = repo_root / WORKFLOW
    flow = (
        workflow_problems(workflow.read_text(encoding="utf-8"), sorted(policy["crates"]))
        if workflow.is_file()
        else [f"{WORKFLOW} does not exist"]
    )
    return evaluate(policy, observed, hits) + flow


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
            seen = observe(sorted(policy["crates"]), args.rust_dir, cargo)
            print(
                json.dumps(
                    {c: {k: sorted(v) for k, v in s.items()} for c, s in sorted(seen.items())},
                    indent=2,
                )
            )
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
