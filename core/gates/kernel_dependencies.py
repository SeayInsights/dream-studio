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
* a direct dependency with no reason, or an empty one;
* a kernel crate built as an edition other than the one the policy pins (2018 or later), since the
  source checker reads paths by the rules of 2018 and later.

The closure is what ``cargo tree --locked -p <crate> -e normal,build --target <triple>`` prints,
for each triple in the policy's ``targets`` (the platforms the binary is built and tested on, tied
to the matrix of ``.github/workflows/rust.yml`` by a test), joined: what the crate needs to build
and run on a shipped platform, with the features that crate alone asks for. That is the
``allow`` list. ``--target all`` alone was rejected for it: it adds the crates only a WebAssembly
target needs (``tokio``, ``wasm-bindgen``) to a binary that is never built for one, so ``allow``
would stop saying what the kernel needs. But a manifest cannot say which platforms are built: a
cargo config ``[build] target``, ``CARGO_BUILD_TARGET`` or ``--target`` builds another, and a
dependency declared only for it (``[target.'cfg(target_os = "freebsd")'.dependencies]``) is in no
shipped closure. So the closure for every target is computed too, and the crates only it holds are
pinned apart, as ``other_targets``; whatever else it holds is refused like the same thing on a
shipped target, and a config ``target`` and a workflow ``env`` or ``--target`` are refused as well.
``cargo metadata`` was tried before that and rejected: it resolves features across the whole
workspace, so a glue crate's feature choice would put ``futures-util`` on ``ds-store``'s list.
Dev-dependencies are test-only, never shipped, and are not counted.

A path in a manifest (``build``, and the ``path`` of ``[lib]``, ``[[bin]]``, ``[[example]]``,
``[[test]]``, ``[[bench]]``) must be plain: ``/``-separated names of ASCII letters, digits, ``_``,
``-`` and ``.``, with no ``.``, ``..``, empty component, backslash, drive, leading ``/`` or name that
ends in a dot. Cargo resolves any other spelling by the rules of the platform it runs on, so the
file the source scan reads may not be the file cargo builds; such a path is refused on every OS,
never normalised.

The names on disk are held to the same rule. Cargo and rustc open ``src/main.rs`` by that spelling,
and a case-insensitive file system (Windows, macOS) answers with ``src/MAIN.RS``, a file the scan,
which reads the names that end in exactly ``.rs``, never read, while Linux ignores it: the gate said
two things about one tree. ``ds-kernel-scan`` lists every directory it walks and refuses, from the
names alone and so alike on every OS, whatever a file system could answer with another file:
a name under ``src/`` with a character outside ASCII letters, digits, ``_``, ``-`` and ``.`` or one
that ends in a dot, a name whose lower case ends in ``.rs`` but which does not end in exactly
``.rs``, a spelling of ``lib.rs``, ``main.rs``, ``mod.rs`` or ``build.rs`` with other case,
``src``, ``bin``, ``Cargo.toml`` and the like spelled with other case, two names of one directory
that differ only in case, and a link; and, in the crate directory and beside a build script, an
entry a file system could take for one of those names (``Cargo.toml.``, ``src ``, a stream, a
character that is not ASCII: ``could_spell``). The repository root, ``rust/``, a ``.cargo``
directory and the directories the policy and the workflow are read through get the same for the
names cargo, rustup and the gate open there, ``rust/`` also for two directories that differ only in
case (a Windows checkout merges ``rust/K`` into ``rust/k``, which a Linux gate never saw) and for a
directory whose name is not plain (``spelling_problems``).

A crate is built from the directory of its own name: cargo builds a workspace member from the
directory its manifest is in, whatever the package is called, and the source scan reads
``rust/<name>``, so a member ``ds-checks`` in ``rust/ds-checks-real`` beside a clean decoy
``rust/ds-checks`` was read as the decoy and built as the other. ``workspace_layout_problems``
refuses, from the manifests and before cargo runs, every form that makes cargo build another
directory (a glob or a path in ``members``, ``exclude``, ``default-members``, a root ``[package]``,
a nested workspace, a ``path`` of a dependency, patch or replacement that is not ``../<crate>`` (in
the manifest of a member; ``<crate>`` in ``rust/Cargo.toml``, which is in ``rust/``) for a listed
member, a link); ``local_package_problems`` then asks cargo (``cargo metadata``) where each path
crate lives, which finds a form the manifest reading does not know.

A kernel crate is also every local crate it links: a path dependency is compiled into it, and a line
added to ``ds-authority`` runs inside ``ds-checks`` and ``ds-spool``. So ``closure_problems`` requires
each workspace crate in the closure of a kernel crate, or of a ``shipped`` crate (one a ``cargo``
command of a workflow compiles with a release profile: ``shipped_problems``), to be a ``crates`` entry, whose source is scanned,
or a row of ``unscanned``, with the reason it may use what it uses. A crate that is neither, a row
for a crate that is scanned, absent, or reached by nothing, and a reason that is not text of
``MIN_REASON`` characters, fail. The reasons are the operator's classification: the source of an
unscanned crate is not read.

Direct dependencies carry a reason in the policy, and a kernel crate may depend only on the
workspace crates the policy names, so a kernel crate cannot start linking glue (``ds-cli``,
``ds-doors``...) without the policy changing in the same review; the crate it links is then scanned
or named (above).

Part of a crate: Cargo has no per-module dependencies, so the egress and sandbox code in
``ds-native`` (``contain`` and ``egress``) cannot have its own closure. The policy records the
whole of ``ds-native`` as kernel-adjacent with its current closure as the allow-list, and
separately holds those modules to the few crates they name today: the source scan fails when any
file of them starts using another one, and when a source file of the crate is in neither a kernel
module nor a glue module the policy names.

Every kernel source file also declares, in the policy, which of ``std::fs``, ``std::net``,
``std::process`` and ``unsafe`` it uses; the scan fails on one it does not declare and on a
declaration it no longer needs.

A build script prints directives to cargo, and one of them (``cargo:rustc-cfg=test``) switches on a
``cfg`` the source scan reads as off. Reading what a script prints cannot be made sound (a string
can be assembled from escapes, constants, ``concat!``, ``include_str!`` and format arguments), so a
kernel crate has none unless the policy lists it under ``build_script``, and a listed one must be
exactly ``fn main()`` holding ``println!``/``print!`` calls of one plain string literal that is a
``cargo:rerun-if-changed=<path>`` or ``cargo:rerun-if-env-changed=<name>`` line; the checker parses
it and refuses every other shape. ``cargo:rustc-flags`` is refused with the rest, not because it
could switch on a ``cfg`` (cargo accepts only ``-l`` and ``-L`` there) but because those change
linking.

What else can change what the source scan read without changing a dependency line is refused
before cargo runs: a toolchain file that names a channel other than the policy's ``toolchain``, a
manifest that uses ``cargo-features`` or sets ``rustflags`` in a profile (nightly cargo accepts
both), a workspace whose ``resolver`` is not 2 or later (dev-dependencies are not counted, which is
true only while their features stay out of the normal build), and a ``[patch]`` or ``[replace]`` in
a kernel crate's own manifest.

The source is read by ``rust/ds-kernel-scan``, a program that parses every file with ``syn``
(this gate builds it with ``cargo build --locked`` and runs it once over the kernel crates), and
not by text patterns; this module only classifies the files it reports and compares them with the
policy. ``syn`` is a build-time tool of the checker, not a dependency of any kernel crate: the
checker is a ``role: tool`` crate of the policy with a closure of its own, and no kernel crate may
reach it. A syntax tree cannot see every effect: what the checker leaves out is listed under
``not_covered`` in the policy and in the document.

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
import tomllib
from pathlib import Path
from typing import Any

import yaml

from core.gates import kernel_workflow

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
    if not isinstance(data.get("toolchain"), str) or not data["toolchain"].strip():
        raise PolicyError(f"{POLICY_NAME} has no 'toolchain': the channel the kernel is built with")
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
                f"{(rust_dir / 'Cargo.lock').as_posix()} is out of date with the manifests (cargo was run with "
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


def local_packages(cargo: str, rust_dir: Path, locked: bool = True) -> list[tuple[str, Path]]:
    """Name and directory of every crate cargo builds from a path, whoever asked for it: the
    members, a path dependency of any kind (``[dev-dependencies]``, ``[target.*.dependencies]``,
    ``[workspace.dependencies]``) and a ``[patch]`` or ``[replace]`` path.

    This is cargo's own answer (``cargo metadata`` without ``--no-deps``: a package that has no
    ``source`` is a path crate), so a form of declaring a path that the manifest reading in
    ``workspace_layout_problems`` does not know is still found. The directory is the one cargo
    reports and is not resolved, so a link stays visible."""
    args = ["metadata", "--format-version", "1"]
    if locked:
        args.append("--locked")
    packages = json.loads(_cargo(cargo, rust_dir, *args))["packages"]
    return [
        (p["name"], Path(p["manifest_path"]).parent) for p in packages if p.get("source") is None
    ]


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
    direct_third, direct_ws, third, ws_closure = set(), set(), set(), set()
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
            ws_closure.add(name)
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
        "workspace_closure": ws_closure,
        "third_party": third,
        "versions": versions,
        "sources": sources,
    }


def _join(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """The union of closures computed for several targets."""
    joined: dict[str, Any] = {
        "direct_third_party": set(),
        "direct_workspace": set(),
        "workspace_closure": set(),
        "third_party": set(),
        "versions": {},
        "sources": {},
    }
    for part in parts:
        for key in ("direct_third_party", "direct_workspace", "workspace_closure", "third_party"):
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
    members: dict[str, Path] | None = None,
) -> dict[str, dict[str, Any]]:
    members = members if members is not None else workspace_members(cargo, rust_dir)
    seen: dict[str, dict[str, Any]] = {}
    for crate in crates:
        if crate not in members:
            raise PolicyError(f"the policy names '{crate}', which is not a crate of rust/")
        parts = []
        for target in [*targets, "all"]:
            args = ["tree", "-p", crate, "-e", "normal,build", "--target", target]
            args += ["--prefix", "depth", "--format", "{p}"]
            if locked:
                args.append("--locked")
            parts.append(parse_tree(_cargo(cargo, rust_dir, *args), members))
        # The last is every target cargo knows: what a dependency declared for a platform the
        # binary is not built for (`[target.'cfg(target_os = "freebsd")'.dependencies]`) would
        # bring in if that platform were ever built, which a config `target` or a `--target` can do.
        seen[crate] = {**_join(parts[:-1]), "every_target": parts[-1]}
    return seen


def other_target_pins(seen: dict[str, Any]) -> list[str]:
    """The ``name@version`` of every crate that only a platform the binary is not shipped for
    needs: the every-target closure less the shipped one."""
    every, shipped = seen["every_target"], seen["versions"]
    return sorted(
        f"{name}@{version}"
        for name in every["third_party"]
        for version in every["versions"][name] - shipped.get(name, set())
    )


def parse_pins(entry: dict[str, Any], key: str = "allow") -> tuple[dict[str, set[str]], list[str]]:
    """The ``key`` list of one crate (its allow-list) as ``{name: {versions}}``, and what is wrong
    with its entries."""
    pins: dict[str, set[str]] = {}
    bad: list[str] = []
    for item in entry.get(key) or []:
        m = _PIN.match(item) if isinstance(item, str) else None
        if m is None:
            bad.append(str(item))
        else:
            pins.setdefault(m.group(1), set()).add(m.group(2))
    return pins, bad


def _versions(values: set[str]) -> str:
    return ", ".join(sorted(values))


def _every_target_problems(
    crate: str,
    entry: dict[str, Any],
    seen: dict[str, Any],
    pins: dict[str, set[str]],
    other: dict[str, set[str]],
) -> list[str]:
    """What the closure for every target (``cargo tree --target all``) holds beyond the shipped one.

    The shipped targets are the only ones the workflow builds, but nothing in a manifest says so: a
    dependency declared for another platform is in no closure above, and a cargo config or a
    ``--target`` that builds that platform would compile it. So the crates only another target
    needs are pinned too, apart (``other_targets``, never mixed into ``allow``, which says what the
    kernel needs on the platforms it ships), and anything else the every-target closure holds, a
    workspace crate and a non-registry source included, is refused like the same thing on a shipped
    target."""
    every = seen["every_target"]
    problems = []
    admitted = {name: versions | other.get(name, set()) for name, versions in pins.items()}
    for name, versions in other.items():
        admitted.setdefault(name, set()).update(versions)
    # (What a shipped platform needs too is already judged against the allow-list above.)
    for dep in sorted(every["third_party"]):
        got = every["versions"][dep] - seen["versions"].get(dep, set())
        if not got:
            continue
        if dep not in admitted:
            problems.append(
                f"{crate}: depends on '{dep}' {_versions(got)} on a platform it is not shipped for "
                f"(cargo tree --target all), which is on neither its allow-list nor its "
                f"other_targets in {POLICY_NAME}"
            )
        elif got - admitted[dep]:
            problems.append(
                f"{crate}: '{dep}' is at version {_versions(got)} on some platform and the policy "
                f"admits {_versions(admitted[dep])}; a version change is a dependency change"
            )
    for name, versions in sorted(other.items()):
        shipped = seen["versions"].get(name, set())
        wanted = every["versions"].get(name, set())
        for version in sorted(versions & shipped):
            problems.append(
                f"{crate}: other_targets names '{name}@{version}', which a shipped platform "
                f"needs; it belongs in the allow-list, not here"
            )
        for version in sorted(versions - wanted):
            problems.append(
                f"{crate}: other_targets names '{name}@{version}', which no platform needs "
                f"(cargo tree --target all); remove it"
            )
    for dep, found in sorted(every["sources"].items()):
        if dep not in seen["sources"]:
            problems.append(
                f"{crate}: '{dep}' does not come from the crates.io registry but from "
                f"{', '.join(sorted(found))} on a platform it is not shipped for; only registry "
                f"crates may be admitted"
            )
    workspace = set(entry.get("workspace") or [])
    reach = set(entry.get("workspace_closure") or [])
    for dep in sorted(every["direct_workspace"] - seen["direct_workspace"] - workspace):
        problems.append(
            f"{crate}: depends on the workspace crate '{dep}' on a platform it is not shipped "
            f"for, which the policy does not allow"
        )
    for dep in sorted(every["workspace_closure"] - seen["workspace_closure"] - reach):
        problems.append(
            f"{crate}: reaches the workspace crate '{dep}' on a platform it is not shipped for, "
            f"which is not in its workspace_closure in {POLICY_NAME}"
        )
    shipped_direct = seen["direct_third_party"]
    for dep in sorted(
        every["direct_third_party"] - shipped_direct - set(entry.get("direct") or {})
    ):
        problems.append(
            f"{crate}: direct dependency '{dep}' (on a platform it is not shipped for) has no "
            f"stated reason in {POLICY_NAME}; list it under `direct` with its reason, and pin it "
            f"in other_targets"
        )
    return problems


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
        other, bad_other = parse_pins(entry, "other_targets")
        for item in bad_other:
            problems.append(
                f"{crate}: the other_targets entry {item!r} is not `name@version` (the version "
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
            if reason is None or (isinstance(reason, str) and not reason.strip()):
                problems.append(
                    f"{crate}: direct dependency '{dep}' has an empty reason in {POLICY_NAME}; "
                    f"say what it is for"
                )
            elif not isinstance(reason, str):
                problems.append(
                    f"{crate}: direct dependency '{dep}' has a reason that is not text "
                    f"({type(reason).__name__}) in {POLICY_NAME}; say what it is for"
                )
        # A dependency declared only for a platform the binary is not shipped for is direct there:
        # it is listed with its reason, and pinned in other_targets (a shipped one, in allow).
        direct_anywhere = seen["direct_third_party"] | seen["every_target"]["direct_third_party"]
        for dep in sorted(set(direct) - direct_anywhere):
            problems.append(
                f"{crate}: the policy lists '{dep}' as direct, but it is not; remove it"
            )
        for dep in sorted(set(direct) - allow - set(other)):
            problems.append(
                f"{crate}: direct dependency '{dep}' is missing from its allow-list (or, for "
                f"one only another platform needs, from other_targets)"
            )
        for dep in sorted(seen["direct_workspace"] - workspace):
            problems.append(
                f"{crate}: depends on the workspace crate '{dep}', which the policy does not allow"
            )
        for dep in sorted(workspace - seen["direct_workspace"]):
            problems.append(
                f"{crate}: the policy allows the workspace crate '{dep}', which it no longer uses"
            )
        reach = set(entry.get("workspace_closure") or [])
        for dep in sorted(seen["workspace_closure"] - reach):
            problems.append(
                f"{crate}: reaches the workspace crate '{dep}', which is not in its "
                f"workspace_closure in {POLICY_NAME}"
            )
        for dep in sorted(reach - seen["workspace_closure"]):
            problems.append(
                f"{crate}: workspace_closure names '{dep}', which it no longer reaches; remove it"
            )
        problems += _every_target_problems(crate, entry, seen, pins, other)
    tools = {c for c, e in policy["crates"].items() if e.get("role") == "tool"}
    for crate, entry in sorted(policy["crates"].items()):
        if crate in tools or crate not in observed:
            continue
        reached = (
            set(entry.get("workspace") or []) | set(entry.get("workspace_closure") or [])
        ) | (observed[crate]["workspace_closure"])
        for tool in sorted(reached & tools):
            problems.append(
                f"{crate}: depends on the tool crate '{tool}': a build-time tool is not a kernel "
                f"dependency, and no kernel crate may reach it"
            )
    for crate in sorted(set(observed) - set(policy["crates"])):
        problems.append(f"{crate}: observed but not in the policy")
    return problems + list(source_problems or [])


# --- the local crates that are compiled into the kernel or the shipped binary ----------------

# A reason shorter than this says nothing: "glue" is four characters and no reason.
MIN_REASON = 40


def _reached(seen: dict[str, Any]) -> set[str]:
    """Every workspace crate a closure holds, on a shipped platform or on any platform cargo knows."""
    return set(seen["workspace_closure"]) | set(seen["every_target"]["workspace_closure"])


def closure_problems(
    policy: dict[str, Any], observed: dict[str, dict[str, Any]], members: dict[str, Path]
) -> list[str]:
    """Every local crate compiled into a kernel crate or into the shipped binary is scanned or named.

    A kernel crate is its own code and every path dependency of it: a crate that ``ds-checks``
    links is compiled into ``ds-checks``, and a line added to it runs in the kernel whether or not
    the crate is listed. So each local crate in the closure of a kernel crate (``crates``, but
    for the tools) or of a shipped binary (``shipped``) must be in ``crates`` (its source is
    scanned) or in ``unscanned`` (named as out of scope, with a reason that says why it may use
    what it uses). ``observed`` holds a closure for each of those crates; ``members`` is the
    workspace."""
    crates = policy["crates"]
    shipped = policy.get("shipped")
    unscanned = policy.get("unscanned")
    problems: list[str] = []
    if shipped is None:
        shipped = []
    if not isinstance(shipped, list) or not all(isinstance(c, str) for c in shipped):
        problems.append(f"`shipped` in {POLICY_NAME} is not a list of crate names")
        shipped = []
    if unscanned is None:
        unscanned = {}
    if not isinstance(unscanned, dict):
        problems.append(f"`unscanned` in {POLICY_NAME} is not a table of crate to reason")
        unscanned = {}
    for crate in sorted(set(shipped) - set(members)):
        problems.append(f"`shipped` in {POLICY_NAME} names '{crate}', which rust/ does not have")
    roots = sorted(c for c, e in crates.items() if e.get("role") != "tool")
    reached: dict[str, set[str]] = {}
    for root in sorted({*roots, *(c for c in shipped if c in members)}):
        seen = observed.get(root)
        if seen is None:
            problems.append(f"{root}: no closure was computed for it")
            continue
        for crate in _reached(seen):
            reached.setdefault(crate, set()).add(root)
        if root in shipped:
            reached.setdefault(root, set()).add(root)
    for crate in sorted(reached):
        if crate in crates or crate in unscanned:
            continue
        by = ", ".join(sorted(reached[crate] - {crate}) or [crate])
        problems.append(
            f"{crate}: is compiled into {by} and is neither scanned (a `crates` entry of "
            f"{POLICY_NAME}) nor named in `unscanned` with a reason: a local crate a kernel crate "
            f"or the shipped binary links is its code"
        )
    for crate, reason in sorted(unscanned.items(), key=lambda item: str(item[0])):
        if crate in crates:
            problems.append(
                f"{crate}: is in `unscanned` and in `crates` of {POLICY_NAME}: it is scanned or "
                f"it is not"
            )
        elif crate not in members:
            problems.append(
                f"{crate}: `unscanned` in {POLICY_NAME} names it, but rust/ has no such crate; "
                f"remove it"
            )
        elif crate not in reached:
            problems.append(
                f"{crate}: `unscanned` in {POLICY_NAME} names it, but no kernel crate or shipped "
                f"binary compiles it any more; remove it"
            )
        if not isinstance(reason, str):
            problems.append(
                f"{crate}: its `unscanned` reason is not text ({type(reason).__name__}); say why "
                f"it may use what it uses"
            )
        elif len(reason.strip()) < MIN_REASON:
            problems.append(
                f"{crate}: its `unscanned` reason is {len(reason.strip())} characters, under "
                f"{MIN_REASON}; say why it may use what it uses"
            )
    return problems


def shipped_problems(
    shipped: Any,
    workflows: dict[str, str],
    repo_root: Path,
    members: list[str],
    other_workspaces: Any = None,
    unread_steps: Any = None,
) -> list[str]:
    """The crates the workflows compile with a release profile are the policy's ``shipped``, compared
    in both directions, and every other workspace a workflow builds in is named in
    ``other_workspaces`` (a row no workflow reaches is stale). A step that runs a script file, a
    build tool, an action or another program that can run cargo unseen is refused unless
    ``unread_steps`` names it with a reason (a row no step uses is stale too).

    ``workflows`` is the text of every file under ``.github/workflows``. A ``cargo`` command that
    builds, installs or runs code is read to the packages it compiles (``kernel_workflow.cargo_builds``
    lists the spellings and what is set aside) or refused as a form not read; it is never skipped.
    The list of what is compiled into the binary is the workflows', not a second opinion."""
    problems: list[str] = []
    if other_workspaces is None:
        other_workspaces = {}
    if not isinstance(other_workspaces, dict):
        problems.append(
            f"`other_workspaces` in {POLICY_NAME} is not a table of directory to reason"
        )
        other_workspaces = {}
    if unread_steps is None:
        unread_steps = {}
    if not isinstance(unread_steps, dict):
        problems.append(f"`unread_steps` in {POLICY_NAME} is not a table of name to reason")
        unread_steps = {}
    built, reached, refused, used = kernel_workflow.read_workflows(
        workflows,
        repo_root,
        members,
        sorted(str(d) for d in other_workspaces),
        sorted(str(k) for k in unread_steps),
    )
    problems += refused
    for name, reason in sorted(unread_steps.items(), key=lambda item: str(item[0])):
        if str(name) not in used:
            problems.append(
                f"{name}: `unread_steps` in {POLICY_NAME} names it, but no step of a workflow "
                f"runs it any more; remove it"
            )
        if not isinstance(reason, str) or len(reason.strip()) < MIN_REASON:
            problems.append(
                f"{name}: its `unread_steps` reason is not text of {MIN_REASON} characters; say "
                f"why running it compiles nothing into the shipped binary"
            )
    listed = set(shipped) if isinstance(shipped, list) else set()
    for crate in sorted(set(built) - listed):
        problems.append(
            f"{built[crate][0]} compiles `{crate}` with a release profile, which `shipped` in "
            f"{POLICY_NAME} does not name: what is compiled into the binary is held to the policy"
        )
    for crate in sorted(listed - set(built)):
        problems.append(
            f"`shipped` in {POLICY_NAME} names '{crate}', which no workflow under "
            f"{kernel_workflow.WORKFLOWS_DIR.as_posix()} compiles with a release profile; remove it"
        )
    for directory, reason in sorted(other_workspaces.items(), key=lambda item: str(item[0])):
        manifest = repo_root / str(directory) / "Cargo.toml"
        if directory not in reached:
            problems.append(
                f"{directory}: `other_workspaces` in {POLICY_NAME} names it, but no workflow "
                f"builds in it any more; remove it"
            )
        if not manifest.is_file():
            problems.append(
                f"{directory}: `other_workspaces` in {POLICY_NAME} names it, but it has no Cargo.toml"
            )
        if not isinstance(reason, str) or len(reason.strip()) < MIN_REASON:
            problems.append(
                f"{directory}: its `other_workspaces` reason is not text of {MIN_REASON} "
                f"characters; say why a build there is not the shipped binary"
            )
    return problems


# --- the source of the kernel modules -------------------------------------------------------

# What a kernel file may use, besides the crates it names: the four things the policy declares.
CAPABILITIES = ("fs", "net", "process", "unsafe")
# The workspace crate that reads the source (rust/ds-kernel-scan, with ``syn``): built here and
# run once over every crate that is kernel code.
SCANNER_CRATE = "ds-kernel-scan"


def _under(rel: str, name: str) -> bool:
    """Is ``rel`` (relative to ``src/``) the file ``<name>.rs`` or inside the directory ``<name>``?"""
    return rel == f"{name}.rs" or rel.split("/")[0] == name


def _manifest(crate_dir: Path) -> dict[str, Any]:
    try:
        return tomllib.loads((crate_dir / "Cargo.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise PolicyError(f"cannot read {crate_dir.name}/Cargo.toml: {exc}") from exc


# A name in a manifest path: ASCII letters, digits, ``_``, ``-`` and ``.``, the same alphabet the
# source scan allows a name under ``src/`` (rust/ds-kernel-scan/src/layout.rs), and not ending in a
# dot. Anything else is a character some file system reads as something else: a drive or a data
# stream (``:``), a separator (backslash), a name folded or normalised (Unicode), a name trimmed (a
# trailing dot or space), a line end (``$`` of a regex matches before a final newline).
_PLAIN_NAME = re.compile(r"[A-Za-z0-9_.-]+")


def _plain_path(path: Any) -> bool:
    """Is ``path`` a relative path written plainly: made of ``/``-separated names of ASCII letters,
    digits, ``_``, ``-`` and ``.``, with no ``.``, ``..`` or empty component (so no leading,
    trailing or doubled ``/``), no backslash, no drive and no name that ends in a dot?

    Cargo resolves any other spelling by the rules of the platform it runs on: a backslash is a
    separator on Windows and a letter of a file name on Linux and macOS, ``nope/../x.rs`` does not
    resolve lexically on Linux when ``nope`` does not exist, ``x.rs:stream`` opens a data stream of
    ``x.rs`` on Windows, and a Unicode name is folded or normalised by macOS. A path read one way
    here and the other way by cargo is a file the source scan did not read, so a manifest path that
    is not plain is refused, on every platform, and never normalised."""
    return isinstance(path, str) and all(
        part not in (".", "..") and _PLAIN_NAME.fullmatch(part) and not part.endswith(".")
        for part in path.split("/")
    )


_BIN_ROOT = re.compile(r"src/(?:main\.rs|bin/[^/]+\.rs|bin/[^/]+/main\.rs)")


def _default_root(kind: str, path: str) -> bool:
    """Is ``path`` where cargo looks for the root of a ``kind`` target (``lib`` or ``bin``) when the
    manifest says nothing, and where the source scan looks for it too?"""
    return path == "src/lib.rs" if kind == "lib" else bool(_BIN_ROOT.fullmatch(path))


def _not_plain(crate: str, what: str, path: Any) -> str:
    return (
        f"{crate}: Cargo.toml {what} {path!r}, which is not a plain relative path (names of ASCII "
        f"letters, digits, `_`, `-` and `.` only, none ending in a dot; no `.`, `..` or empty "
        f"component, no backslash, no drive, not absolute): cargo resolves it by the rules of "
        f"its platform and the source scan would read another file"
    )


def _manifest_sources(crate: str, crate_dir: Path) -> tuple[list[str], list[str]]:
    """The build scripts of ``crate`` (relative to the crate), and what is wrong with the manifest
    for the source scan: the targets whose source is not under ``src/``, and the forms that hide
    or multiply the build script.

    A build script runs at build time with the privileges of the build, so it is kernel code and
    is scanned like the rest. A library or binary whose ``path`` leaves ``src/`` would be code
    the scan of ``src/`` never sees. A ``[project]`` table (the old spelling of ``[package]``,
    which cargo still reads) would put the script, the edition and every other key of the package
    where this reads nothing, so it is refused; so is a ``build`` that is a list of scripts.

    Every path (``build`` and the ``path`` of a target) must be plain (see ``_plain_path``): one
    that is not is refused where it stands, never normalised and never looked up as written."""
    manifest = _manifest(crate_dir)
    problems = []
    if "project" in manifest:
        problems.append(
            f"{crate}: Cargo.toml has a [project] table, the old spelling of [package], which the "
            f"source scan does not read (a build script or an edition set there is hidden from "
            f"it); write [package]"
        )
    package = manifest.get("package") or {}
    build = package.get("build")
    names: list[str] = []
    if isinstance(build, list):
        problems.append(
            f"{crate}: Cargo.toml sets build to a list of build scripts, and a kernel crate has at "
            f"most one (the policy lists a single reason for it)"
        )
        names = [item for item in build if isinstance(item, str)]
    elif build is True or build is None:
        names = ["build.rs"]
    elif isinstance(build, str):
        names = [build]
    elif build is not False:
        problems.append(
            f"{crate}: Cargo.toml sets build to {build!r}, which is neither a path nor a boolean"
        )
    scripts = []
    for name in names:
        if not _plain_path(name):
            problems.append(_not_plain(crate, "names the build script", name))
        elif (crate_dir / name).is_file():
            scripts.append(name)
    # A file the scan takes for a module of the library is not read as the root it is: the names an
    # `extern crate` there adds to every module of its crate are lost. So a root is only where the
    # scan looks for it, and a manifest that moves one, or that turns off the discovery of the
    # roots in `src/`, is refused.
    for key in ("autolib", "autobins"):
        if package.get(key) is False:
            problems.append(
                f"{crate}: Cargo.toml sets {key} = false, so the roots under src/ are not the "
                f"ones the source scan reads"
            )
    kinds = ("lib", "bin", "example", "test", "bench")
    for kind in kinds:
        entries = manifest.get(kind) or []
        for target in [entries] if isinstance(entries, dict) else entries:
            path = target.get("path")
            if path is None:
                continue
            if not _plain_path(path):
                problems.append(_not_plain(crate, f"gives a [{kind}] target the path", path))
            elif kind in ("lib", "bin") and not path.startswith("src/"):
                problems.append(
                    f"{crate}: Cargo.toml builds a target from {path}, outside src/, which the "
                    f"source scan does not read"
                )
            elif path.startswith("src/") and not (
                kind in ("lib", "bin") and _default_root(kind, path)
            ):
                problems.append(
                    f"{crate}: Cargo.toml builds a {kind} target from {path}, which is not where "
                    f"the source scan looks for a root (src/lib.rs; src/main.rs, src/bin/<name>.rs "
                    f"or src/bin/<name>/main.rs)"
                )
    return scripts, problems


def _norm(name: str) -> str:
    return name.replace("-", "_")


def _externs(rust_dir: Path, crate_dir: Path) -> dict[str, str]:
    """The dependencies of a crate as its source names them: ``{identifier: real crate}``, both with
    ``-`` written ``_``. A dependency renamed in ``Cargo.toml`` (``l = { package = "libc" }``, also
    through ``[workspace.dependencies]``) is known by the name it is renamed to, and the scan
    reports it as the crate it is."""
    manifest = _manifest(crate_dir)
    inherited = ((_manifest(rust_dir).get("workspace") or {}).get("dependencies")) or {}
    tables = []
    for holder in [manifest, *((manifest.get("target") or {}).values())]:
        if isinstance(holder, dict):
            tables += [holder.get("dependencies"), holder.get("build-dependencies")]
    out: dict[str, str] = {}
    for table in tables:
        for key, spec in (table or {}).items():
            real = key
            if isinstance(spec, dict):
                if spec.get("workspace") is True and isinstance(inherited.get(key), dict):
                    real = inherited[key].get("package", key)
                real = spec.get("package", real)
            out[_norm(key)] = _norm(str(real))
    return out


def scanner_binary(cargo: str, rust_dir: Path, locked: bool = True) -> Path:
    """Build ``ds-kernel-scan`` and return the path of the program."""
    args = ["build", "-p", SCANNER_CRATE, "--message-format=json"]
    if locked:
        args.append("--locked")
    for line in _cargo(cargo, rust_dir, *args).splitlines():
        try:
            message = json.loads(line)
        except ValueError:
            continue
        target = message.get("target") or {}
        if (
            message.get("reason") == "compiler-artifact"
            and target.get("name") == SCANNER_CRATE
            and "bin" in (target.get("kind") or [])
            and message.get("executable")
        ):
            return Path(message["executable"])
    raise PolicyError(f"cargo built {SCANNER_CRATE} but reported no program for it")


def run_scanner(binary: Path, requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Send ``requests`` (``{"dir", "extra", "build_scripts", "externs"}`` for each crate) to the
    checker and return its answer for each: ``{"dir", "error", "files"}``."""
    done = subprocess.run(
        [str(binary)],
        input=json.dumps({"crates": requests}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if done.returncode != 0:
        raise PolicyError(
            f"{SCANNER_CRATE} failed ({done.returncode}): {done.stderr.strip()[-400:]}"
        )
    try:
        answered = json.loads(done.stdout)["crates"]
    except (ValueError, KeyError, TypeError) as exc:
        raise PolicyError(
            f"{SCANNER_CRATE} printed something that is not its report: {exc}"
        ) from exc
    if len(answered) != len(requests):
        raise PolicyError(f"{SCANNER_CRATE} answered for {len(answered)} of {len(requests)} crates")
    return answered


def scan_crates(
    binary: Path, rust_dir: Path, crates: list[str]
) -> tuple[dict[str, dict[str, dict[str, Any]]], dict[str, list[str]]]:
    """What the source checker reports for each crate: ``{crate: {file relative to the crate:
    {crates, capabilities, refusals, excluded}}}``, and ``{crate: [a sentence for each name under
    the crate that a file system could open as another file than the one the scan read]}``."""
    requests = []
    for crate in crates:
        crate_dir = rust_dir / crate
        scripts, _ = _manifest_sources(crate, crate_dir)
        requests.append(
            {
                "dir": str(crate_dir),
                "extra": scripts,
                "build_scripts": scripts,
                "externs": _externs(rust_dir, crate_dir),
            }
        )
    reports, layout = {}, {}
    for crate, answer in zip(crates, run_scanner(binary, requests)):
        if answer.get("error"):
            raise PolicyError(f"{crate}: {SCANNER_CRATE}: {answer['error']}")
        if not isinstance(answer.get("layout"), list):
            # An older program that does not report names would pass every spelling unread.
            raise PolicyError(f"{crate}: {SCANNER_CRATE} did not report the names under the crate")
        reports[crate] = answer["files"]
        layout[crate] = answer["layout"]
    return reports, layout


def build_script_problems(crate: str, entry: dict[str, Any], scripts: list[str]) -> list[str]:
    """What is wrong with the build scripts of ``crate``, short of their shape.

    A build script can switch a ``cfg`` predicate on for the library it builds (``println!
    ("cargo:rustc-cfg=test")``), so code the source scan drops as test-only is compiled in. A kernel
    crate therefore has none, unless the policy lists it under ``build_script`` with the reason it
    is needed. What a listed script may do is not decided here: the checker holds each script of
    ``scripts`` to one fixed shape (``fn main()`` printing plain ``rerun-if-changed`` and
    ``rerun-if-env-changed`` lines, see ``rust/ds-kernel-scan/src/build_script.rs``) and reports
    every other as a refusal of its file, which ``capability_problems`` passes on."""
    reason = entry.get("build_script")
    problems: list[str] = []
    if not scripts:
        if reason is not None:
            problems.append(
                f"{crate}: {POLICY_NAME} lists a build script ({reason}), but the crate has none; "
                f"remove build_script"
            )
        return problems
    if not isinstance(reason, str) or not reason.strip():
        problems.append(
            f"{crate}: has a build script ({', '.join(scripts)}), which can switch on a cfg the "
            f"source scan reads as off; a kernel crate has none unless {POLICY_NAME} lists it as "
            f"build_script with a reason"
        )
    return problems


def kernel_sources(
    rust_dir: Path, crate: str, entry: dict[str, Any], files: dict[str, dict[str, Any]]
) -> tuple[list[str], list[str]]:
    """The source files of ``crate`` that are kernel code (paths relative to the crate), and what
    is wrong with the split.

    A crate whose whole role is ``kernel`` is all kernel (the files that are compiled only into a
    test build aside). For ``kernel-adjacent`` crates ``kernel_modules`` names the modules that are
    kernel (``modules``) and the ones that are not (``glue``); ``lib.rs`` is scanned, and a file in
    none of them is a problem, so a new module cannot arrive unclassified and unscanned. A build
    script is always kernel."""
    crate_dir = rust_dir / crate
    scripts, problems = _manifest_sources(crate, crate_dir)
    problems += build_script_problems(crate, entry, scripts)
    live = sorted(path for path, report in files.items() if not report["excluded"])
    sources = [path for path in live if path.startswith("src/")]
    if not sources:
        raise PolicyError(f"{crate}: has no source files under src/")
    modules = entry.get("kernel_modules")
    chosen = [path for path in live if path in scripts]
    if not modules:
        chosen += sources
    else:
        kernel, glue = list(modules.get("modules") or []), list(modules.get("glue") or [])
        src = crate_dir / "src"
        for name in kernel + glue:
            if not (src / f"{name}.rs").is_file() and not (src / name).is_dir():
                raise PolicyError(
                    f"{crate}: module '{name}' has neither src/{name}.rs nor src/{name}/"
                )
        for path in sources:
            rel = path[len("src/") :]
            if rel == "lib.rs" or any(_under(rel, n) for n in kernel):
                chosen.append(path)
            elif not any(_under(rel, n) for n in glue):
                problems.append(
                    f"{crate}: src/{rel} is in neither a kernel module nor a glue "
                    f"module of {POLICY_NAME}; say which, so it is scanned or knowingly left out"
                )
    return sorted(set(chosen)), problems


def module_violations(
    entry: dict[str, Any],
    chosen: list[str],
    files: dict[str, dict[str, Any]],
    crate_deps: set[str],
) -> list[tuple[str, str]]:
    """Crates the kernel modules of a crate name in their source beyond the ones declared.

    ``crate_deps`` is every direct third-party dependency of the whole crate; a kernel file that
    names a crate that is not in the module allow-list is reported as ``(file, dependency)``, the
    file relative to the crate and the dependency spelled as in ``Cargo.toml``."""
    allowed = {_norm(name) for name in (entry.get("kernel_modules") or {}).get("allow") or []}
    spelled = {_norm(name): name for name in crate_deps}
    found: list[tuple[str, str]] = []
    for path in chosen:
        for name in sorted(set(files[path]["crates"]) - allowed):
            found.append((path, spelled.get(name, name)))
    return found


def capability_problems(
    crate: str, entry: dict[str, Any], chosen: list[str], files: dict[str, dict[str, Any]]
) -> list[str]:
    """Each kernel file's use of ``fs``, ``net``, ``process`` and ``unsafe`` against its declaration
    in the crate's ``capabilities`` (a file not listed declares none), and everything the scan
    refuses to read in it."""
    declared = entry.get("capabilities") or {}
    problems: list[str] = []
    for path in sorted(set(declared) - set(chosen)):
        problems.append(f"{crate}: capabilities names {path}, which is not a kernel source file")
    for path in chosen:
        used = set(files[path]["capabilities"])
        for what in files[path]["refusals"]:
            problems.append(f"{crate}: kernel file {path} {what}")
        want = set(declared.get(path) or [])
        for cap in sorted(want - set(CAPABILITIES)):
            problems.append(f"{crate}: {path} declares '{cap}', which is not one of the four")
        for cap in sorted(used - want):
            problems.append(
                f"{crate}: kernel file {path} uses {cap}, which {POLICY_NAME} does not declare for it"
            )
        for cap in sorted((want & set(CAPABILITIES)) - used):
            problems.append(
                f"{crate}: {path} declares {cap} but no longer uses it; remove it from capabilities"
            )
    return problems


EDITIONS = ("2018", "2021", "2024")


def _edition_of(rust_dir: Path, manifest: dict[str, Any]) -> tuple[str | None, str]:
    """The edition a manifest's package asks for and where it says so; ``None`` when it names none
    (cargo then builds it as 2015)."""
    spec = (manifest.get("package") or {}).get("edition")
    if isinstance(spec, dict):  # edition.workspace = true
        if spec.get("workspace") is not True:
            return str(spec), "Cargo.toml"
        shared = ((_manifest(rust_dir).get("workspace") or {}).get("package") or {}).get("edition")
        return (None if shared is None else str(shared)), "the workspace"
    return (None if spec is None else str(spec)), "Cargo.toml"


def edition_problems(rust_dir: Path, policy: dict[str, Any], crates: list[str]) -> list[str]:
    """Every kernel crate is built as the edition the policy pins, and the pin is 2018 or later.

    The source checker reads paths by the rules of edition 2018 and later: under 2015 a path
    written ``::name`` is an item of the crate root and ``use name::x`` is relative to the root, so
    a file would mean something the checker did not read."""
    pinned = policy.get("edition")
    if str(pinned) not in EDITIONS:
        return [
            f"{POLICY_NAME} pins edition {pinned!r}; it must be one of {', '.join(EDITIONS)} "
            f"(2018 or later: the source checker reads paths by those rules)"
        ]
    problems = []
    for crate in crates:
        manifest = _manifest(rust_dir / crate)
        if "project" in manifest:
            continue  # refused as a whole by _manifest_sources; a missing edition is not the news
        edition, where = _edition_of(rust_dir, manifest)
        if edition != str(pinned):
            got = (
                f"edition {edition} (from {where})" if edition else "no edition (cargo builds 2015)"
            )
            problems.append(
                f"{crate}: Cargo.toml has {got}, and {POLICY_NAME} pins edition {pinned} for "
                f"every kernel crate (2018 or later)"
            )
        targets = [manifest.get("lib") or {}]
        for kind in ("bin", "example", "test", "bench"):
            targets += list(manifest.get(kind) or [])
        for target in targets:
            own = target.get("edition")
            if own is not None and str(own) != str(pinned):
                problems.append(
                    f"{crate}: a target of Cargo.toml has edition {own}, and {POLICY_NAME} pins "
                    f"edition {pinned} for every kernel crate"
                )
    return problems


def source_problems(
    rust_dir: Path,
    policy: dict[str, Any],
    observed: dict[str, dict[str, Any]],
    binary: Path,
) -> list[str]:
    """The kernel source of every crate of the policy that is not a tool, read by the source
    checker: the edition each crate is built as, the split into kernel and glue, the crates the
    kernel modules name, and the capabilities each file uses."""
    crates = sorted(c for c, e in policy["crates"].items() if e.get("role") != "tool")
    problems: list[str] = edition_problems(rust_dir, policy, crates)
    reports, layout = scan_crates(binary, rust_dir, crates)
    for crate in crates:
        problems += [f"{crate}: {item}" for item in layout[crate]]
        entry, files = policy["crates"][crate], reports[crate]
        chosen, split = kernel_sources(rust_dir, crate, entry, files)
        problems += split
        if entry.get("kernel_modules"):
            for path, dep in module_violations(
                entry, chosen, files, observed[crate]["direct_third_party"]
            ):
                problems.append(
                    f"{crate}: kernel module {path} uses '{dep}', which is not in its module "
                    f"allow-list"
                )
        problems += capability_problems(crate, entry, chosen, files)
    return problems


# --- who the workspace crates are, and where crates may come from ------------------------------


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _not_its_directory(name: str, directory: Path, rust_dir: Path) -> str | None:
    """Why ``directory`` is not where the crate ``name`` lives, ``rust/<name>``; ``None`` when it is.

    Cargo builds a workspace member from the directory its manifest is in, whatever the package is
    called, and the source scan reads ``rust/<name>``: a member ``ds-checks`` that lives in
    ``rust/ds-checks-real`` is evil code beside a clean decoy at ``rust/ds-checks``. The parent is
    compared resolved (``rust/`` itself may be reached through a link) and the name as spelled, and
    the directory may not itself be a link, since a checkout without links writes a text file
    there and the OS decides what is built."""
    shown = _shown(directory, rust_dir.parent)
    if directory.parent.resolve() != rust_dir.resolve() or directory.name != name:
        return (
            f"the crate '{name}' is built from the directory {shown}, not rust/{name}: the source "
            f"scan reads rust/{name}, and cargo builds the directory the manifest is in; a "
            f"crate lives in the directory of its name"
        )
    if _is_link(directory):
        return (
            f"the directory {shown} of the crate '{name}' is a symbolic link or a junction: cargo "
            f"builds what it points at, and a checkout that cannot make links writes a text "
            f"file there"
        )
    return None


def local_package_problems(rust_dir: Path, packages: list[tuple[str, Path]]) -> list[str]:
    """Every crate cargo builds from a path (``local_packages``) must be in ``rust/<its name>``."""
    found = []
    for name, directory in sorted(packages, key=lambda item: (item[0], str(item[1]))):
        why = _not_its_directory(name, directory, rust_dir)
        if why:
            found.append(f"{why} (cargo metadata)")
    return found


def member_problems(policy: dict[str, Any], members: dict[str, Path], rust_dir: Path) -> list[str]:
    """The workspace crates against the policy's ``workspace_members``.

    A workspace crate is not third-party, so the closure does not list it; a new one, or one
    renamed to a registry crate's name and patched in, would otherwise be invisible. The set is
    pinned, no member may carry the name of a crate the kernel admits from the registry, and each
    lives in ``rust/<its name>`` (the directory the source scan reads)."""
    pinned = set(policy.get("workspace_members") or [])
    problems = []
    for name, directory in sorted(members.items()):
        why = _not_its_directory(name, directory, rust_dir)
        if why:
            problems.append(why)
    for name in sorted(set(members) - pinned):
        problems.append(
            f"workspace crate '{name}' is not in workspace_members of {POLICY_NAME}: a new or "
            f"renamed member is a policy change"
        )
    for name in sorted(pinned - set(members)):
        problems.append(
            f"workspace_members of {POLICY_NAME} names '{name}', which rust/ no longer has; remove it"
        )
    registry: dict[str, set[str]] = {}
    for entry in policy["crates"].values():
        for name, versions in parse_pins(entry)[0].items():
            registry.setdefault(name, set()).update(versions)
    for name in sorted(set(members) & set(registry)):
        problems.append(
            f"workspace crate '{name}' has the name of the registry crate '{name}' "
            f"({_versions(registry[name])}) the kernel admits: a substitute under a registry name"
        )
    return problems


# What a cargo config file may not set: where crates come from, and what runs in place of the
# compiler or linker. Whole tables at the top, and the keys of ``[build]`` and ``[target.*]``.
_CONFIG_KEYS = (
    "source",
    "patch",
    "replace",
    "paths",
    "registries",
    "env",
    "include",
    "http",
    "unstable",
)
_BUILD_KEYS = (
    "rustc",
    "rustc-wrapper",
    "rustc-workspace-wrapper",
    "rustdoc",
    "rustflags",
    "target",
)
_TARGET_KEYS = ("linker", "runner", "rustflags")


def _rustflags_keys(table: Any, prefix: str) -> list[str]:
    """The dotted name of every ``rustflags`` key anywhere below ``table``."""
    found: list[str] = []
    if isinstance(table, dict):
        for key, value in sorted(table.items()):
            if key == "rustflags":
                found.append(f"{prefix}.{key}")
            else:
                found += _rustflags_keys(value, f"{prefix}.{key}")
    return found


def _refused_config(config: dict[str, Any]) -> list[str]:
    found = [key for key in _CONFIG_KEYS if key in config]
    found += _rustflags_keys(config.get("profile"), "profile")
    build = config.get("build")
    if isinstance(build, dict):
        found += [f"build.{key}" for key in _BUILD_KEYS if key in build]
    target = config.get("target")
    if isinstance(target, dict):
        for triple, table in sorted(target.items()):
            if isinstance(table, dict):
                found += [f"target.{triple}.{key}" for key in _TARGET_KEYS if key in table]
                # ``[target.<triple>.<links>]``: a table that overrides a build script's output
                found += [
                    f"target.{triple}.{name}"
                    for name, sub in sorted(table.items())
                    if isinstance(sub, dict)
                ]
    return found


TOOLCHAIN_FILES = ("rust-toolchain.toml", "rust-toolchain")


def toolchain_problems(repo_root: Path, rust_dir: Path, policy: dict[str, Any]) -> list[str]:
    """A ``rust-toolchain`` or ``rust-toolchain.toml`` of the repository root or of ``rust/`` that
    names anything but the channel the policy pins.

    rustup reads these files before it runs cargo, so a ``nightly`` channel there makes cargo
    accept the unstable manifest and rustc flags the gate cannot see (``cargo-features``, a
    profile's ``rustflags``: both switch on a ``cfg(test)`` the source scan dropped). The workflow
    installs the pinned channel and the files are not otherwise present, so one that appears is
    compared whole: its ``channel`` must be the pin, and a ``path`` (a toolchain read from a
    directory) is not readable at all."""
    pin = str(policy.get("toolchain"))
    problems = []
    seen: set[Path] = set()
    for base in (repo_root, rust_dir):
        for name in TOOLCHAIN_FILES:
            path = (base / name).resolve()
            if path in seen or not path.is_file():
                continue
            seen.add(path)
            shown = (base / name).relative_to(repo_root).as_posix()
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                problems.append(f"{shown} cannot be read ({exc}), so its toolchain is unknown")
                continue
            try:
                spec = tomllib.loads(text).get("toolchain")
            except tomllib.TOMLDecodeError:
                spec = None
            if not isinstance(spec, dict):
                spec = None
            if spec is None and name == "rust-toolchain" and len(text.split()) == 1:
                spec = {"channel": text.strip()}  # the old form: the channel alone
            if spec is None:
                problems.append(
                    f"{shown} is not a toolchain file the gate can read (a [toolchain] table with "
                    f"a channel, or for rust-toolchain the channel alone)"
                )
            elif "path" in spec:
                problems.append(
                    f"{shown} names a toolchain by `path`, which the gate cannot read; the policy "
                    f"pins the channel {pin!r}"
                )
            elif spec.get("channel") != pin:
                problems.append(
                    f"{shown} pins the toolchain channel {spec.get('channel')!r}, and "
                    f"{POLICY_NAME} pins {pin!r}: another channel (a nightly) accepts cargo and "
                    f"rustc options the source scan does not read"
                )
    return problems


def _manifest_flag_problems(
    label: str, manifest: dict[str, Any], workspace_root: bool
) -> list[str]:
    """The keys of one manifest that change how a crate is compiled without changing a dependency.

    ``cargo-features`` opts the manifest into nightly keys (``profile-rustflags`` makes a profile's
    ``rustflags`` real: ``[profile.dev.package.k] rustflags = ["--cfg", "test"]`` compiled
    ``#[cfg(test)]`` code into a build the source scan read as without it); both are refused, and a
    profile's ``rustflags`` wherever it is spelled. A ``[patch]`` or ``[replace]`` is read by cargo
    only in the workspace root, so one in a crate's own manifest is a redirect that does not take
    effect today and is refused as the surprise it would be."""
    problems = []
    if "cargo-features" in manifest:
        problems.append(
            f"{label} uses `cargo-features`, which opts the manifest into unstable cargo keys the "
            f"gate does not read; the policy cannot admit that"
        )
    for key in _rustflags_keys(manifest.get("profile"), "profile"):
        problems.append(
            f"{label} sets `{key}`, a nightly cargo key that passes rustc flags (`--cfg test` "
            f"among them) the source scan does not read; the policy cannot admit that"
        )
    if not workspace_root:
        for key in ("patch", "replace"):
            if key in manifest:
                problems.append(
                    f"{label} has a [{key}] table, which only the workspace manifest may have; "
                    f"it redirects where a dependency comes from"
                )
    return problems


# The names cargo, rustup and the gate open by their exact spelling. A file system can answer a
# request for ``rust-toolchain.toml`` with ``RUST-TOOLCHAIN.TOML`` (Windows, macOS fold case), with
# ``rust-toolchain.toml.`` (Windows drops a trailing dot or space), with ``rust-toolchain.toml::$DATA``
# (a data stream) or with a Unicode spelling (macOS normalises and folds), and a case-sensitive one
# answers none of them, so the same tree would be judged by the OS that holds it. Any such entry is
# refused, on every OS, and the gate never reads a file by a name it is not spelled with.
_CONFIG_NAMES = ("Cargo.toml", "Cargo.lock", "rust-toolchain", "rust-toolchain.toml", ".cargo")
_CARGO_DIR_NAMES = ("config", "config.toml")
# How many ASCII characters one that is not ASCII may stand for (the Rust side says the same).
_UNICODE_STANDS_FOR = 3


def could_spell(name: str, canon: str) -> bool:
    """Could a file system answer a request for ``canon`` with the entry ``name``, which is not
    spelled as ``canon``?

    From the first ``:`` on is a data stream and is dropped; a trailing dot or space is dropped;
    ASCII case is ignored; and a character that is not ASCII stands for any text of up to three
    characters, or none (macOS ignores some code points and folds or normalises others). It is
    decided from the names alone, wider than any one file system's rule, so that the answer is the
    same on every OS: ``rust/ds-kernel-scan/src/layout.rs`` has the same function (``could_spell``)
    and the same table of cases."""
    if name == canon:
        return False
    key = name.split(":", 1)[0].rstrip(". ")
    want = canon.lower()
    reached = {0}
    for char in key:
        if char.isascii():
            reached = {i + 1 for i in reached if i < len(want) and want[i] == char.lower()}
        else:
            reached = {
                j for i in reached for j in range(i, min(i + _UNICODE_STANDS_FOR, len(want)) + 1)
            }
    return len(want) in reached


def _beside(shown: str, entry: str) -> str:
    return entry if shown in ("", ".") else f"{shown}/{entry}"


def reserved_name_problems(shown: str, names: list[str], reserved: tuple[str, ...]) -> list[str]:
    """The entries of a directory (``shown`` is its path from the repository root, ``names`` what
    it lists) that a file system could take for one of the ``reserved`` names, which are spelled
    otherwise: the names cargo, rustup and this gate open by their exact spelling there."""
    found = []
    for entry in sorted(names):
        for name in reserved:
            if could_spell(entry, name):
                found.append(
                    f"{_beside(shown, entry)} is spelled other than `{name}`: cargo, rustup and "
                    f"this gate open `{name}` by that name, and a file system that folds case, "
                    f"drops a trailing dot or space, reads `:` as a data stream or folds Unicode "
                    f"(Windows, macOS) can answer with this entry where a case-sensitive one does "
                    f"not, so the gate would judge the tree by the OS it runs on; rename it"
                )
    return found


def case_pair_problems(shown: str, names: list[str]) -> list[str]:
    """Two of ``names`` (the entries of one directory that cargo or the gate use) that differ only
    in case: two entries on Linux, and on Windows or macOS a checkout merges them into one, which
    is whichever the checkout wrote last. Decided from the names alone."""
    groups: dict[str, list[str]] = {}
    for entry in names:
        groups.setdefault(entry.lower(), []).append(entry)
    return [
        f"{_beside(shown, group[0])} and {', '.join(_beside(shown, e) for e in group[1:])} differ "
        f"only in case: two entries where the file system keeps case and one where it does not "
        f"(a Windows or macOS checkout merges them), so the gate would judge the tree by the OS "
        f"it runs on; keep one"
        for _, entries in sorted(groups.items())
        for group in [sorted(entries)]
        if len(group) > 1
    ]


def crate_directory_problems(shown: str, names: list[str]) -> list[str]:
    """Names of the directories of ``rust/`` (a workspace member is one of them) that are not
    plain: ASCII letters, digits, ``_``, ``-`` and ``.``, none ending in a dot. Cargo opens a crate
    directory by the name the workspace gives it, and a file system may fold, trim or normalise
    another spelling to it."""
    return [
        f"{_beside(shown, entry)} is a directory of {shown}/ with a name that is not plain (ASCII "
        f"letters, digits, `_`, `-` and `.`, none ending in a dot): cargo opens a crate directory "
        f"by the name the workspace gives it, and a file system may fold, trim or normalise this "
        f"one to another directory"
        for entry in sorted(names)
        if not (_PLAIN_NAME.fullmatch(entry) and not entry.endswith("."))
    ]


def _listing(directory: Path) -> tuple[list[str], list[str]]:
    """The names in ``directory``, and those of them that are not regular files (directories and
    links). Nothing when it cannot be listed."""
    try:
        with os.scandir(directory) as scan:
            entries = sorted(scan, key=lambda e: e.name)
        return [e.name for e in entries], [
            e.name for e in entries if not e.is_file(follow_symlinks=False)
        ]
    except OSError:
        return [], []


def _names_read(repo_root: Path, rust_dir: Path, crates: tuple[str, ...]) -> dict[Path, set[str]]:
    """Every directory whose entries the gate or cargo open by their spelling, and those names:
    the repository root and ``rust/`` (the configuration names, and ``rust``, the policy's and
    the workflow's path from the root, and the crates of the policy), a ``.cargo`` of each, the
    directories the policy and the workflow are read through, and each crate's ``Cargo.toml``."""
    reserved: dict[Path, set[str]] = {}
    for base in dict.fromkeys((repo_root, rust_dir)):
        reserved.setdefault(base, set()).update(_CONFIG_NAMES)
        reserved.setdefault(base / ".cargo", set()).update(_CARGO_DIR_NAMES)
    reserved.setdefault(repo_root, set()).add("rust")
    reserved.setdefault(rust_dir, set()).update(crates)
    for crate in crates:
        reserved.setdefault(rust_dir / crate, set()).add("Cargo.toml")
    for rel in (POLICY, WORKFLOW):
        here = repo_root
        for part in rel.parts:
            reserved.setdefault(here, set()).add(part)
            here = here / part
    return reserved


def _shown(directory: Path, repo_root: Path) -> str:
    """``directory`` as a path from the repository root; a ``--rust-dir`` elsewhere shows as it is."""
    try:
        return directory.relative_to(repo_root).as_posix()
    except ValueError:
        return directory.as_posix()


def spelling_problems(repo_root: Path, rust_dir: Path, crates: tuple[str, ...] = ()) -> list[str]:
    """Names of the repository root, ``rust/``, a ``.cargo`` directory, the directories the policy
    and the workflow are read through, and the crates of the policy that a file system could take
    for one cargo, rustup or the gate open by their exact spelling (``RUST-TOOLCHAIN.TOML``,
    ``Cargo.toml.``, ``.CARGO/Config.toml``, ``Rust/``, ``K/`` beside ``k/``); two crate directories
    of ``rust/`` that differ only in case; and a crate directory of ``rust/`` whose name is not
    plain. A refusal is from the names alone, so it is the same on every OS."""
    problems: list[str] = []
    for directory, reserved in _names_read(repo_root, rust_dir, crates).items():
        names, others = _listing(directory)
        problems += directory_name_problems(
            _shown(directory, repo_root),
            names,
            others if directory == rust_dir else [],
            tuple(sorted(reserved)),
        )
    return problems


def directory_name_problems(
    shown: str, names: list[str], crate_dirs: list[str], reserved: tuple[str, ...]
) -> list[str]:
    """What is wrong with the ``names`` a directory lists (``shown`` is its path from the repository
    root): an entry a file system could take for a ``reserved`` name; two entries of the ones cargo
    or the gate use that differ only in case (the reserved names, and ``crate_dirs``, which for
    ``rust/`` are all its directories: any of them may be a workspace member); and a crate
    directory whose name is not plain. It reads no file system, so the same names are refused on
    every OS."""
    problems = reserved_name_problems(shown, names, reserved)
    used = {n for n in names if n in reserved or any(could_spell(n, r) for r in reserved)}
    problems += crate_directory_problems(shown, crate_dirs)
    return problems + case_pair_problems(shown, sorted(used | set(crate_dirs)))


def source_config_problems(repo_root: Path, rust_dir: Path, policy: dict[str, Any]) -> list[str]:
    """Ways to change where cargo gets a crate, or what builds it, without changing a dependency
    line.

    A ``[source]`` replacement, a ``paths`` override, a ``[patch]``, ``[registries]``, ``[env]`` or
    ``[unstable]`` table, a profile's ``rustflags``, or a compiler, wrapper, linker or runner in a
    cargo config file of the repository or of ``rust/``, hands cargo other code under the name and
    version of an admitted crate or runs other code in its place, and ``cargo tree`` prints nothing
    for it. Config of that kind is refused outright. In the workspace manifest a ``[replace]`` is
    refused outright and a ``[patch]`` is allowed only for a crate the policy names under
    ``patches``; ``cargo-features`` and a profile's ``rustflags`` are refused in any manifest of
    the policy; the workspace must use resolver 2 or later; and a toolchain file must name the
    policy's channel (``toolchain_problems``). These are read before cargo runs, so a config that
    breaks cargo is reported as what it is.

    Dev-dependencies are not part of the closure, and need not be: they are built only for tests,
    benches and examples, and under resolver 2 their features are not unified into the normal build
    (under resolver 1 they are, and would change what a dependency compiles without any line of
    the allow-list changing), which is why the resolver is pinned here. Build-dependencies run at
    build time and are in the closure (``-e normal,build``)."""
    problems = spelling_problems(repo_root, rust_dir, tuple(sorted(policy["crates"])))
    seen: set[Path] = set()
    for base in (repo_root, rust_dir):
        for name in (".cargo/config.toml", ".cargo/config"):
            path = (base / name).resolve()
            if path in seen or not path.is_file():
                continue
            seen.add(path)
            try:
                config = tomllib.loads(path.read_text(encoding="utf-8"))
            except tomllib.TOMLDecodeError as exc:
                raise PolicyError(f"cannot read {path}: {exc}") from exc
            for key in _refused_config(config):
                problems.append(
                    f"{(base / name).relative_to(repo_root).as_posix()} sets `{key}`, which "
                    f"changes where cargo gets crates or what builds them; the policy cannot "
                    f"admit that"
                )
    manifest = _manifest(rust_dir)
    allowed = set(policy.get("patches") or [])
    for registry, table in sorted((manifest.get("patch") or {}).items()):
        for crate in sorted(table):
            if crate not in allowed:
                problems.append(
                    f"rust/Cargo.toml patches '{crate}' ({registry}); add it to `patches` in "
                    f"{POLICY_NAME} if that is intended"
                )
    for crate in sorted(manifest.get("replace") or {}):
        problems.append(
            f"rust/Cargo.toml has a [replace] entry for '{crate}', which is not allowed"
        )
    problems += _manifest_flag_problems("rust/Cargo.toml", manifest, True)
    resolver = (manifest.get("workspace") or {}).get("resolver")
    if resolver not in ("2", "3"):
        problems.append(
            f"rust/Cargo.toml has resolver {resolver!r} for the workspace, and the policy needs "
            f'"2" or later: under resolver 1 the features of a dev-dependency are unified into '
            f"the normal build, which the closure (without dev-dependencies) would not show"
        )
    for crate in sorted(policy["crates"]):
        member = rust_dir / crate / "Cargo.toml"
        if member.is_file():
            problems += _manifest_flag_problems(
                f"{crate}/Cargo.toml", _manifest(rust_dir / crate), False
            )
    return problems + toolchain_problems(repo_root, rust_dir, policy)


# --- where cargo builds each crate from ---------------------------------------------------------

# A dependency table of a manifest, and of a ``[target.<cfg>]`` table. Cargo still reads the
# underscore spellings of the last two, so they are read as well.
_DEPENDENCY_TABLES = (
    "dependencies",
    "dev-dependencies",
    "build-dependencies",
    "dev_dependencies",
    "build_dependencies",
)


def _path_dependencies(manifest: dict[str, Any]) -> list[tuple[str, Any]]:
    """Every ``path`` a manifest gives a crate, as ``(where it is written, the path)``: a dependency
    of any table (also under ``[target.*]``), ``[workspace.dependencies]``, ``[patch]`` and
    ``[replace]``."""
    tables: list[tuple[str, Any]] = []
    holders = [("", manifest)]
    for cfg, table in sorted((manifest.get("target") or {}).items()):
        holders.append((f"[target.{cfg}] ", table))
    for label, holder in holders:
        for name in _DEPENDENCY_TABLES:
            tables.append((f"{label}[{name}]", (holder or {}).get(name)))
    tables.append(
        ("[workspace.dependencies]", (manifest.get("workspace") or {}).get("dependencies"))
    )
    for registry, table in sorted((manifest.get("patch") or {}).items()):
        tables.append((f"[patch.{registry}]", table))
    tables.append(("[replace]", manifest.get("replace")))
    found: list[tuple[str, Any]] = []
    for label, table in tables:
        for key, spec in sorted((table or {}).items()) if isinstance(table, dict) else []:
            if isinstance(spec, dict) and "path" in spec:
                found.append((f"{label} {key}", spec["path"]))
    return found


def _plain_name(name: Any) -> bool:
    return (
        isinstance(name, str)
        and name not in (".", "..")
        and _PLAIN_NAME.fullmatch(name) is not None
        and not name.endswith(".")
    )


def _manifest_or_none(directory: Path) -> dict[str, Any] | None:
    try:
        return tomllib.loads((directory / "Cargo.toml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None


def _crate_dir_problems(
    repo_root: Path, rust_dir: Path, name: str, why: str, members: list[str]
) -> list[str]:
    """What is wrong with ``rust/<name>`` as the directory of the crate ``name`` that ``why`` names:
    it is not a real directory, it is a link, it holds no manifest, its package is called another
    name, it is not a listed member."""
    directory = rust_dir / name
    shown = _shown(directory, repo_root)
    if not directory.is_dir():
        return [f"{why}: the directory {shown} does not exist"]
    if _is_link(directory):
        return [
            f"{why}: the directory {shown} is a symbolic link or a junction: cargo builds what it "
            f"points at, and a checkout that cannot make links writes a text file there"
        ]
    manifest = _manifest_or_none(directory)
    if manifest is None:
        return [f"{why}: {shown}/Cargo.toml cannot be read as a manifest"]
    package = (manifest.get("package") or {}).get("name")
    if package is None:
        return [
            f"{why}: {shown}/Cargo.toml has no [package] table naming a crate (a [project] table "
            f"is not one): a crate lives in the directory of its name (rust/<name>)"
        ]
    if package != name:
        return [
            f"{why}: the directory {shown} builds the crate {package!r}, not '{name}': a crate "
            f"lives in the directory of its name (rust/<name>)"
        ]
    if name not in members:
        return [
            f"{why}: the crate '{name}' ({shown}) is not listed in `members` of rust/Cargo.toml; "
            f"cargo would make it a member all the same, because it lies below the workspace root"
        ]
    return []


def _target_path_problems(crate: str, manifest: dict[str, Any]) -> list[str]:
    """The paths a manifest gives to the sources of a crate that is not scanned: none may leave the
    crate directory or be spelled so that a platform resolves it otherwise."""
    problems = []
    build = (manifest.get("package") or {}).get("build")
    if isinstance(build, str) and not _plain_path(build):
        problems.append(_not_plain(crate, "names the build script", build))
    for kind in ("lib", "bin", "example", "test", "bench"):
        entries = manifest.get(kind) or []
        for target in [entries] if isinstance(entries, dict) else entries:
            path = target.get("path") if isinstance(target, dict) else None
            if path is not None and not _plain_path(path):
                problems.append(_not_plain(crate, f"gives a [{kind}] target the path", path))
    return problems


def workspace_layout_problems(repo_root: Path, rust_dir: Path, policy: dict[str, Any]) -> list[str]:
    """Where cargo builds each crate from, read from the manifests before cargo runs.

    The source scan reads ``rust/<name>`` for each crate of the policy, and the dependency closure
    is cargo's. They are the same code only while every crate lives in the directory of its name,
    so this refuses, each with the directory and the name it concerns, every manifest form that
    lets cargo build a crate from another place than ``rust/<name>``:

    * a ``members`` entry that is not one plain directory name (a glob, a path, ``.``, ``..``), a
      directory of ``rust/`` that does not hold the package of that name, a member that is a link;
    * an ``exclude`` or a ``default-members`` (they change what ``cargo build`` builds), a
      ``[package]`` in ``rust/Cargo.toml`` (the root would be a member of its own, in ``rust/``),
      a ``Cargo.toml`` in the repository root (``cargo build`` there builds that workspace);
    * a member that has a ``[workspace]`` (a nested workspace) or a ``package.workspace``, and one
      whose manifest has no ``[package]`` of that name (a ``[project]`` table is one);
    * a ``path`` of a dependency of any table (``[dev-dependencies]``, ``[build-dependencies]``,
      ``[target.*.*dependencies]``), of ``[workspace.dependencies]``, ``[patch]`` or ``[replace]``
      that is not spelled ``../<name>`` (``<name>`` in ``rust/Cargo.toml``), or whose directory is
      not that crate or not a member;
    * a source path of a member that is not a kernel crate that leaves its directory or is not
      plain (a kernel crate's are held to more by ``_manifest_sources``).

    Every spelling is compared as written and never normalised. ``local_package_problems`` asks
    cargo the same question afterwards, which finds whatever this does not know to look for."""
    problems: list[str] = []
    if os.path.lexists(repo_root / "Cargo.toml"):
        problems.append(
            f"{_shown(repo_root / 'Cargo.toml', repo_root)} exists: a manifest in the repository "
            f"root is a second workspace, and `cargo build` run there builds it and not rust/; "
            f"the gate reads rust/Cargo.toml only"
        )
    root_manifest = rust_dir / "Cargo.toml"
    if _is_link(root_manifest):
        problems.append(f"{_shown(root_manifest, repo_root)} is a symbolic link or a junction")
    manifest = _manifest(rust_dir)
    workspace = manifest.get("workspace")
    if not isinstance(workspace, dict):
        return problems + [f"{_shown(root_manifest, repo_root)} has no [workspace] table"]
    if "package" in manifest or "project" in manifest:
        problems.append(
            f"{_shown(root_manifest, repo_root)} has a [package] table: the root would be a member "
            f"of its own, built from rust/ and not from rust/<name>; the workspace root has none"
        )
    for key in ("exclude", "default-members"):
        if workspace.get(key) not in (None, []):
            problems.append(
                f"{_shown(root_manifest, repo_root)} sets `{key}` in [workspace], which changes "
                f"what `cargo build` builds from the members it lists; the policy cannot admit that"
            )
    listed = workspace.get("members")
    names: list[str] = []
    if not isinstance(listed, list) or not listed:
        problems.append(f"{_shown(root_manifest, repo_root)} has no `members` list in [workspace]")
    for entry in listed if isinstance(listed, list) else []:
        if not _plain_name(entry):
            problems.append(
                f"{_shown(root_manifest, repo_root)} lists the member {entry!r}, which is not one "
                f"plain directory name of rust/ (a glob, a path, `.` or `..` makes cargo build a "
                f"directory the source scan did not read)"
            )
        else:
            names.append(entry)
    kernel = {c for c, e in policy["crates"].items() if e.get("role") != "tool"}
    for name in names:
        why = f"workspace member '{name}'"
        found = _crate_dir_problems(repo_root, rust_dir, name, why, names)
        problems += found
        if found:
            continue
        member = _manifest(rust_dir / name)
        shown = _shown(rust_dir / name / "Cargo.toml", repo_root)
        if "workspace" in member:
            problems.append(
                f"{why}: {shown} has a [workspace] table: a nested workspace is a second root, and "
                f"cargo refuses or builds what it says"
            )
        if "workspace" in (member.get("package") or {}):
            problems.append(
                f"{why}: {shown} sets package.workspace, which names another workspace root than "
                f"rust/Cargo.toml"
            )
        if name not in kernel:
            problems += _target_path_problems(name, member)
        problems += _dependency_path_problems(repo_root, rust_dir, name, member, names)
    problems += _dependency_path_problems(repo_root, rust_dir, None, manifest, names)
    return problems


def _dependency_path_problems(
    repo_root: Path,
    rust_dir: Path,
    member: str | None,
    manifest: dict[str, Any],
    members: list[str],
) -> list[str]:
    """The ``path`` of each dependency, patch and replacement of one manifest (``member`` is the
    crate it belongs to, ``None`` for ``rust/Cargo.toml``), against ``../<name>`` (``<name>`` from
    ``rust/Cargo.toml``): a crate of the workspace, in the directory of its name."""
    own = _shown(rust_dir / (f"{member}/Cargo.toml" if member else "Cargo.toml"), repo_root)
    problems = []
    for where, path in _path_dependencies(manifest):
        if not isinstance(path, str):
            problems.append(f"{own} {where} has a path that is not text: {path!r}")
            continue
        parts = path.split("/")
        want = ".." if member else None
        name = parts[-1]
        spelled = _plain_name(name) and parts[:-1] == ([want] if want else [])
        if not spelled:
            shape = "../<crate>" if member else "<crate>"
            problems.append(
                f"{own} {where} has the path {path!r}, which is not `{shape}` with <crate> one "
                f"plain directory of rust/: cargo builds the directory it names, which the source "
                f"scan does not read unless it is rust/<its package name>"
            )
            continue
        problems += _crate_dir_problems(
            repo_root, rust_dir, name, f"{own} {where} (path {path!r})", members
        )
    return problems


# --- the CI workflow: see core.gates.kernel_workflow ---------------------------------------------

WORKFLOW = kernel_workflow.WORKFLOW


def _workflow_texts(repo_root: Path) -> dict[str, str]:
    """Every file of ``.github/workflows``, by repository-relative name."""
    directory = repo_root / kernel_workflow.WORKFLOWS_DIR
    files = [p for p in directory.glob("*") if p.is_file()] if directory.is_dir() else []
    return {
        (kernel_workflow.WORKFLOWS_DIR / p.name).as_posix(): p.read_text(encoding="utf-8")
        for p in sorted(files)
        if p.suffix.lower() in (".yml", ".yaml")
    }


WORKFLOW_NAME = kernel_workflow.WORKFLOW_NAME
workflow_problems = kernel_workflow.workflow_problems


def check(
    repo_root: Path = REPO_ROOT,
    rust_dir: Path | None = None,
    locked: bool = True,
    scanner: Path | None = None,
):
    """Run the whole check; return the list of problems (empty means the policy holds).

    ``scanner`` is a built ``ds-kernel-scan`` to use instead of building it from ``rust_dir``."""
    rust = rust_dir or repo_root / "rust"
    policy = load_policy(repo_root)
    config = source_config_problems(repo_root, rust, policy)
    if config:
        return config  # cargo would run under this config, so what it reports could not be trusted
    layout = workspace_layout_problems(repo_root, rust, policy)
    if layout:
        return layout  # cargo would build crates from places the source scan does not read
    cargo = find_cargo()
    if cargo is None:
        raise PolicyError(
            "cargo is not installed, so the kernel dependency policy cannot be checked "
            "(a gate that cannot run is not a pass)"
        )
    members = workspace_members(cargo, rust)
    shipped = [c for c in policy.get("shipped") or [] if c in members and c not in policy["crates"]]
    everything = observe(
        sorted(policy["crates"]) + sorted(shipped),
        rust,
        cargo,
        policy["targets"],
        locked=locked,
        members=members,
    )
    observed = {c: everything[c] for c in policy["crates"]}
    source = member_problems(policy, members, rust)
    source += closure_problems(policy, everything, members)
    source += local_package_problems(rust, local_packages(cargo, rust, locked=locked))
    binary = scanner or scanner_binary(cargo, rust, locked=locked)
    source += source_problems(rust, policy, observed, binary)
    workflow = repo_root / WORKFLOW
    kernel = sorted(c for c, e in policy["crates"].items() if e.get("role") != "tool")
    source += kernel_workflow.coverage_problems((policy.get("workflow") or {}).get("steps"), kernel)
    if workflow.is_file():
        text = workflow.read_text(encoding="utf-8")
        flow = workflow_problems(
            text,
            sorted(policy["crates"]),
            policy["targets"],
            policy.get("ci_job", kernel_workflow.CI_JOB),
            (policy.get("workflow") or {}).get("steps"),
        )
    else:
        flow = [f"{WORKFLOW_NAME} does not exist"]
    flow += shipped_problems(
        policy.get("shipped"),
        _workflow_texts(repo_root),
        repo_root,
        sorted(members),
        policy.get("other_workspaces"),
        policy.get("unread_steps"),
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
                    "other_targets": other_target_pins(s),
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
