"""Local Rust gate for the pre-push run.

A pull request's Rust CI runs on one operating system only (ubuntu); the macOS and Windows runs
and the release build happen after the merge, on main (``.github/workflows/rust.yml``). What
stands in for the Windows run before the merge is this gate, run on the machine that pushes:
format, clippy with warnings denied, and the workspace tests.

It runs only when the branch changes something the Rust workflow itself watches: the same
``paths`` list, read from the workflow file, so the two cannot drift apart.

Exit codes:
  0 - nothing the Rust workflow watches changed, running in CI, or every command passed
  1 - a command failed, or ``cargo`` is not installed (a gate that cannot run is not a pass)

After the cargo commands it runs the kernel dependency policy
(``core.gates.kernel_dependencies``): the kernel crates may depend only on the crates
``canonical/policies/kernel-dependencies.yaml`` names.

After the workspace tests it re-runs the golden-fixture parity tests in check mode, the same
commands the Rust workflow's "Golden fixtures match the Python reference" step runs. The
workspace tests only replay the committed fixtures; a change to the Python the fixtures were
recorded from passes them here and fails in CI, which is how a stale fixture got to a pull
request. Check mode runs the live Python reference and fails when a fixture no longer matches.

Last, it builds the debug ``ds-rs`` and runs the install checks the workflow's "Python harness against
the ds-rs binary" step runs: the Python launcher and the Rust doors answering the same commands.
They are marked ``install_check``, so no other gate collects them, and a change to what Python
answers (or to what a Rust door declines) showed there first, in CI.

One test is skipped here and nowhere else: ``an_unresolvable_host_is_a_refusal_not_a_hang`` in
``ds-native`` resolves a name that no sandbox or offline machine can resolve, so it fails for
reasons that are not the code's. It still runs in CI.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from core.gates import kernel_dependencies

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = Path(".github/workflows/rust.yml")
GOLDEN_CRATES = (
    "ds-events",
    "ds-spool",
    "ds-authority",
    "ds-doors",
    "ds-cmds",
    "ds-queries",
    "ds-store",
    "ds-projections",
    "ds-analytics",
    "ds-install",
)
HARNESS_FILES = (
    "tests/install_checks/test_native_ds_rs.py",
    "tests/install_checks/test_native_contain.py",
    "tests/install_checks/test_ds_rust_routing.py",
    "tests/install_checks/test_ds_rust_routing_local_reads.py",
    "tests/install_checks/test_ds_rust_work_order_routing.py",
    "tests/install_checks/test_ds_rust_query_routing.py",
    "tests/install_checks/test_ds_rs_launchers.py",
)
SKIPPED_TESTS = ("an_unresolvable_host_is_a_refusal_not_a_hang",)


def watched_patterns(workflow_text: str) -> list[str]:
    """The ``pull_request`` ``paths`` globs of the Rust workflow, negations included."""
    section = re.search(r"(?m)^  pull_request:\n(.*?)(?=^  \w|\Z)", workflow_text, re.S)
    if section is None:
        raise ValueError("the Rust workflow has no pull_request trigger")
    paths = re.search(r"(?m)^    paths:\n((?:      - .*\n)+)", section.group(1))
    if paths is None:
        raise ValueError("the Rust workflow's pull_request trigger lists no paths")
    return re.findall(r'^      - "(.*)"\s*$', paths.group(1), re.M)


def _glob_to_regex(glob: str) -> re.Pattern[str]:
    out, i = [], 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def triggers(changed: list[str], patterns: list[str]) -> list[str]:
    """The changed files GitHub would match: later patterns override earlier ones, ``!`` excludes."""
    compiled = [(p.startswith("!"), _glob_to_regex(p.lstrip("!"))) for p in patterns]
    hit = []
    for path in changed:
        matched = False
        for negated, rx in compiled:
            if rx.match(path):
                matched = not negated
        if matched:
            hit.append(path)
    return hit


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    ).stdout


def changed_files() -> list[str]:
    """Files this branch changes against main, plus the working tree."""
    base = ""
    for ref in ("origin/main", "main"):
        base = _git("merge-base", ref, "HEAD").strip()
        if base:
            break
    names = set(_git("diff", "--name-only", f"{base}...HEAD").split()) if base else set()
    names |= set(_git("diff", "--name-only", "HEAD").split())
    return sorted(names)


def find_cargo() -> str | None:
    found = shutil.which("cargo")
    if found:
        return found
    candidate = Path.home() / ".cargo" / "bin" / ("cargo.exe" if os.name == "nt" else "cargo")
    return str(candidate) if candidate.is_file() else None


def failure_report(output: str, tail: int = 25) -> str:
    """What a failed cargo run said that matters: the failing tests, the panics, the last lines.

    The pre-push runner shows only the end of a gate's output, so a failure that scrolled past
    would otherwise be invisible."""
    lines = output.splitlines()
    marks = ("FAILED", "panicked at", "error[", "error:", "warning:")
    picked = [ln for ln in lines if any(m in ln for m in marks)]
    return "\n".join([*picked[:40], "...", *lines[-tail:]])


def clean_env(env: dict[str, str]) -> dict[str, str]:
    """``env`` without any ``GIT_*`` variable.

    git sets ``GIT_DIR`` (and ``GIT_INDEX_FILE``, ``GIT_WORK_TREE``) for a hook. The Rust tests
    run ``git init`` and ``git commit`` in temporary directories; with those variables inherited
    they act on the repository being pushed instead: a first run of this gate committed
    ``initial`` / ``work on ...`` fixtures onto the pushed branch and left its index in ruins.
    """
    return {k: v for k, v in env.items() if not k.upper().startswith("GIT_")}


def commands() -> list[list[str]]:
    skip = [arg for name in SKIPPED_TESTS for arg in ("--skip", name)]
    return [
        ["cargo", "fmt", "--check"],
        ["cargo", "clippy", "--workspace", "--all-targets", "--", "-D", "warnings"],
        ["cargo", "test", "--workspace", "--no-fail-fast", "--", *skip],
    ]


def golden_commands() -> list[list[str]]:
    """The commands of the workflow's golden-fixture step, each run with ``DS_GOLDEN=check``."""
    return [
        [
            "cargo",
            "test",
            *("-p " + " -p ".join(GOLDEN_CRATES)).split(),
            "--tests",
            "--",
            "--test-threads=4",
        ],
        ["cargo", "test", "-p", "ds-checks", "--test", "main_ci_parity"],
        ["cargo", "test", "-p", "ds-cli", "--test", "local_reads_parity"],
        ["cargo", "test", "-p", "ds-cli", "--bin", "ds-rs", "pulse"],
    ]


def harness_binary() -> Path:
    """The debug ``ds-rs`` a pull request's harness step runs (there is no release build)."""
    name = "ds-rs.exe" if os.name == "nt" else "ds-rs"
    return REPO_ROOT / "rust" / "target" / "debug" / name


def harness_command() -> list[str]:
    return [sys.executable, "-m", "pytest", "-m", "install_check", *HARNESS_FILES, "-q"]


def main() -> int:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print("rust-local: running in CI; the Rust workflow runs these commands itself.")
        return 0
    patterns = watched_patterns((REPO_ROOT / WORKFLOW).read_text(encoding="utf-8"))
    hit = triggers(changed_files(), patterns)
    if not hit:
        print("rust-local: no file the Rust workflow watches changed; nothing to run.")
        return 0
    cargo = find_cargo()
    if cargo is None:
        print(
            "rust-local: cargo is not installed, so the Rust checks cannot run here. "
            "Install rustup (https://rustup.rs) or push from a machine that has it.",
            file=sys.stderr,
        )
        return 1
    print(f"rust-local: {len(hit)} watched file(s) changed (first: {hit[0]}); running the checks.")
    golden_env = {"DS_GOLDEN": "check", "DS_PYTHON": sys.executable}
    harness_env = {"DS_RS_BIN": str(harness_binary())}
    build = ["cargo", "build", "-p", "ds-cli", "--bin", "ds-rs"]
    steps: list[tuple[list[str], dict[str, str], Path]] = [
        *((c, {}, REPO_ROOT / "rust") for c in commands()),
        *((c, golden_env, REPO_ROOT / "rust") for c in golden_commands()),
        (build, {}, REPO_ROOT / "rust"),
        (harness_command(), harness_env, REPO_ROOT),
    ]
    for cmd, extra, cwd in steps:
        if cmd[0] == "cargo":
            cmd[0] = cargo
        print("rust-local: $", *(f"{k}={v}" for k, v in extra.items()), *cmd[1:], flush=True)
        done = subprocess.run(
            cmd,
            cwd=cwd,
            env={**clean_env(dict(os.environ)), **extra},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if done.returncode != 0:
            print(failure_report(done.stdout or ""), file=sys.stderr)
            print(f"rust-local: FAILED: {Path(cmd[0]).stem} {' '.join(cmd[1:3])}", file=sys.stderr)
            return 1
    # After the cargo runs, so the sources are already fetched: about a second, no network.
    print("rust-local: kernel dependency policy", flush=True)
    try:
        problems = kernel_dependencies.check(REPO_ROOT)
    except kernel_dependencies.PolicyError as exc:
        problems = [str(exc)]
    if problems:
        print("\n".join(problems), file=sys.stderr)
        print("rust-local: FAILED: kernel dependency policy", file=sys.stderr)
        return 1
    print("rust-local: all passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
