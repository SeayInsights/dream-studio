"""Run the tests the blast-radius gate says must run before merge.

THE HALF THAT WAS NEVER WRITTEN. `core.gates.blast_radius.evaluate` computes the impact
set -- "the dependent pytest nodes that must run before merge", in its own words -- and
its docstring says the set "is always included so the matrix step can run the dependent
tests". No matrix step ever did. pr-smoke printed the list and ran a fixed ten files
instead: 105 of 6,747 tests, 1.6% of the suite. Its own failure banner even says "the
pr-smoke subset misses them".

Measured on PR #786, the fix for five failures that three green PRs had landed on main:
the gate computed 36 dependent test files, pr-smoke ran none, and that set contained the
tests for four of the five. Running what the gate already printed would have caught them
before merge, at ~100s.

TWO SOURCES, BECAUSE REFERENCE SELECTION IS BLIND TO ONE KIND OF TEST. The impact set
selects a test when its text names a changed module. A test that scans a source tree by
glob -- `emitters/` must not import sqlite3, every projection must stay read-only --
names no module and can never be selected that way, and that is exactly the fifth
failure. Those are discovered here by the pattern that defines them, not listed by hand,
so the next one written is included without anyone editing this file.

The union can never be empty: the sweep tests always run, so this step cannot go green
by finding nothing to do. The environment comes from `ci_gate._isolated_test_env`, the
one definition of how CI isolates a pytest run from the operator's home.

``--jobs N`` runs the selection as N pytest processes at once instead of one, because the
selection is the slow part of pr-smoke: on a change to ``tests/conftest.py`` every test is an
impact test, and that took over 70 minutes on ``windows-latest``. Each file goes to exactly one
process (:func:`partition`) and each process gets its own isolated environment, so they share
nothing a sequential run did not already share with its one process. They run inside the one
pr-smoke job, not as extra jobs, so the three required check names stay what they are.
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import re
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

#: A test that walks a source tree rather than importing a module. Each alternative is a
#: spelling found in the suite; the set is what `test_emitter_tool_normalization` and its
#: 17 siblings have in common and nothing else does.
SWEEP_PATTERN = re.compile(
    r"""rglob\(['"]\*\*?/?\*\.py|glob\(['"]\*\*/\*\.py|_python_files\(|\.rglob\("\*\.py"\)"""
)

TEST_ROOTS = ("tests/unit", "tests/integration")

#: Cross-cutting guards that run whatever the diff touches.
#:
#: These were a SEPARATE pr-smoke step -- ten files named in ci.yml -- and they are in
#: neither the impact set nor the sweep class: they do not glob a source tree, and a change
#: to a release gate does not name them. They only ever ran because they were listed, which
#: made ci.yml a second place deciding what pr-smoke runs.
#:
#: They live here now so the union is computed once. A list that must agree with another
#: list by inspection is the arrangement this repo keeps removing.
ALWAYS_RUN = (
    "tests/integration/test_pr_smoke_impact.py",
    "tests/unit/test_contract_atlas_lifecycle.py",
    "tests/unit/test_contract_docs_drift_gate.py",
    "tests/unit/test_ds_update_skill_drift.py",
    "tests/unit/test_fail_open_probe_gate.py",
    "tests/unit/test_fixture_schema_parity_gate.py",
    "tests/unit/test_github_pr_cicd_release_gate.py",
    "tests/unit/test_hanging_detectors.py",
    "tests/unit/test_impact_selection.py",
    "tests/unit/test_locale_decode_gate.py",
    "tests/unit/test_release_gate_lint_baseline_policy.py",
    "tests/unit/test_release_gates_dependency_rules.py",
    "tests/unit/test_seam_payload_to_projection.py",
    "tests/unit/test_test_isolation_gate.py",
)


def sweep_tests(repo_root: Path | str = REPO_ROOT) -> list[str]:
    """Tests that scan source trees, which module-reference selection cannot see."""
    root = Path(repo_root)
    found: list[str] = []
    for rel_root in TEST_ROOTS:
        base = root / rel_root
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("test_*.py")):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if SWEEP_PATTERN.search(text):
                found.append(path.relative_to(root).as_posix())
    return found


#: What decides which tests a directory run of pytest collects: the config files pytest reads.
#: A conftest.py is matched by name wherever it sits.
PYTEST_CONFIG_FILES = frozenset(
    {
        "pytest.toml",
        ".pytest.toml",
        "pytest.ini",
        ".pytest.ini",
        "pyproject.toml",
        "tox.ini",
        "setup.cfg",
    }
)

#: The comparison of the rule-enforcement gate's resolver with pytest's own collection. Its
#: subject is the register and pytest's configuration, which it names by no path, so the
#: impact set reaches it only when the resolver itself changes. Two files, paid once however
#: many register entries a diff touches.
RULE_ENFORCEMENT_TESTS = (
    "tests/unit/test_rule_enforcement_bare_run.py",
    "tests/unit/test_rule_enforcement_gate.py",
)

REGISTER = "canonical/rules.yml"


#: What `_register_test_files` returns when the register cannot be read: a signal the caller
#: acts on (it selects the tests), not an empty answer that reads as "no test is named".
_REGISTER_UNREADABLE: frozenset[str] = frozenset({"<canonical/rules.yml cannot be read>"})


def _register_test_files(root: Path) -> frozenset[str] | set[str]:
    """The test files `canonical/rules.yml` names as enforcers, or `_REGISTER_UNREADABLE`."""
    import yaml

    from core.gates.pytest_collection_rules import CollectionConfigError, CollectionRules

    try:
        rules_config = CollectionRules(root)
        data = yaml.safe_load((root / REGISTER).read_text(encoding="utf-8"))
        rules = data["rules"] if isinstance(data, dict) else data
        named: set[str] = set()
        for rule in rules:
            for ref in rule.get("enforced_by") or []:
                file_part = str(ref).split("::", 1)[0].strip()
                if file_part.endswith(".py") and _is_a_test_file(file_part, rules_config):
                    named.add(file_part)
        return named
    except (
        OSError,
        UnicodeDecodeError,
        yaml.YAMLError,
        CollectionConfigError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        return _REGISTER_UNREADABLE


def _is_a_test_file(path: str, rules: Any) -> bool:
    """A path the register names that pytest's own configuration treats as a test file: under
    `testpaths` when the repo sets them (globs included, whether or not the directory exists
    yet), else named like one. `core/gates/x.py` is an enforcer module, not a test."""
    if rules.testpaths:
        return any(
            path == tp or fnmatch.fnmatchcase(path, tp.rstrip("/") + "/*") for tp in rules.testpaths
        )
    from core.gates.pytest_collection_rules import fnmatch_ex

    return any(fnmatch_ex(pattern, path) for pattern in rules.python_files)


def rule_enforcement_tests(
    changed_files: list[str], repo_root: Path | str = REPO_ROOT
) -> list[str]:
    """The rule-enforcement tests, when a change can alter what the register's enforcers resolve
    to: the register, any pytest config file, any conftest.py, or a test file the register names.

    A register that cannot be read selects them: not knowing which files it names is not
    evidence that none are affected."""
    root = Path(repo_root)
    if not changed_files:
        return []
    names = {p.replace("\\", "/") for p in changed_files}
    if (
        REGISTER in names
        or any(n.rsplit("/", 1)[-1] in PYTEST_CONFIG_FILES for n in names)
        or any(n.rsplit("/", 1)[-1] == "conftest.py" for n in names)
    ):
        return list(RULE_ENFORCEMENT_TESTS)
    named = _register_test_files(root)
    if named is _REGISTER_UNREADABLE or names & named:
        return list(RULE_ENFORCEMENT_TESTS)
    return []


def select_tests(changed_files: list[str], repo_root: Path | str = REPO_ROOT) -> dict[str, Any]:
    """The impact set unioned with the sweep tests, with provenance for the log."""
    from core.gates.blast_radius import compute_impact_set

    root = Path(repo_root)
    impact = compute_impact_set(changed_files, repo_root=root)
    dependent = [t for t in impact["dependent_tests"] if (root / t).is_file()]
    sweep = sweep_tests(root)
    always = [p for p in ALWAYS_RUN if (root / p).is_file()]
    rule = [p for p in rule_enforcement_tests(changed_files, root) if (root / p).is_file()]
    union = sorted(set(dependent) | set(sweep) | set(always) | set(rule))
    return {
        "changed_files": impact["changed_files"],
        "dependent_tests": dependent,
        "sweep_tests": sweep,
        "always_run": always,
        "rule_enforcement_tests": rule,
        "tests": union,
        # Real import-graph ancestors past IMPORT_GRAPH_MAX_DEPTH -- see that
        # constant's docstring in core/gates/blast_radius.py. Propagated (not
        # recomputed) so this step's log is the one place a human or CI actually
        # reads that says whether the closure was truncated.
        "import_graph_truncated_test_count": impact.get("import_graph_truncated_test_count", 0),
    }


def run_pytest(tests: list[str], env: dict[str, str] | None = None) -> int:
    """Run pytest on exactly ``tests`` and return its exit code.

    THE SELECTION GOES THROUGH A FILE, NOT THE COMMAND LINE. Windows refuses a process whose
    command line is longer than 32,767 characters (``WinError 206``) before pytest starts, and
    a change to ``tests/conftest.py`` makes every test an impact test: 769 paths came to 33,123
    characters, so ``windows-latest`` pr-smoke would have failed deterministically while Linux
    and macOS (megabyte limits) passed. pytest reads ``@<file>`` as one argument per line, so
    the selection, its order and the exit code are unchanged.
    """
    fd, name = tempfile.mkstemp(prefix="impact-tests-", suffix=".args")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            # No trailing newline: argparse would turn the empty last line into an empty argument.
            handle.write("\n".join(tests))
        return subprocess.run(
            [sys.executable, "-m", "pytest", f"@{name}", "-q"],
            cwd=REPO_ROOT,
            env=env,
            check=False,
        ).returncode
    finally:
        Path(name).unlink(missing_ok=True)


def partition(tests: list[str], count: int, repo_root: Path | str = REPO_ROOT) -> list[list[str]]:
    """Split ``tests`` into at most ``count`` groups: every file in exactly one, in selection order.

    A pure function of the list and the file sizes on disk (size stands in for run time, as it
    does for Full CI's slices, using the same assignment), so what runs where never depends on
    a runner. A group is never empty and the groups never number more than the files.
    """
    from core.gates.shard_plugin import assign_shards

    root = Path(repo_root)
    count = max(1, min(count, len(tests)))
    if count == 1:
        return [list(tests)]

    def weight(rel: str) -> int:
        try:
            return max((root / rel).stat().st_size, 1)
        except OSError:
            return 1

    assignment = assign_shards({t: weight(t) for t in tests}, count)
    groups: list[list[str]] = [[] for _ in range(count)]
    for rel in tests:
        groups[assignment[rel]].append(rel)
    return groups


def _write_selection(tests: list[str]) -> str:
    fd, name = tempfile.mkstemp(prefix="impact-tests-", suffix=".args")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(tests))
    return name


def run_pytest_parallel(tests: list[str], jobs: int, make_env: Callable[[], dict[str, str]]) -> int:
    """Run ``tests`` as up to ``jobs`` pytest processes at once; non-zero if any of them fails.

    ``make_env`` is called once PER PROCESS. ``_isolated_test_env`` makes a fresh home and a
    fresh database directory each time, and ``tests/conftest.py`` makes a fresh session home in
    every pytest process, so two processes never write into one home. Each process's output is
    printed as it arrives, prefixed with its number, and its exit code is reported at the end.
    """
    groups = partition(tests, jobs)
    if len(groups) == 1:
        return run_pytest(tests, env=make_env())

    total = len(groups)
    lock = threading.Lock()
    files: list[str] = []
    processes: list[subprocess.Popen[str]] = []
    pumps: list[threading.Thread] = []

    def pump(index: int, process: subprocess.Popen[str]) -> None:
        assert process.stdout is not None
        for line in process.stdout:
            with lock:
                stream = sys.stdout
                rendered = f"[{index}/{total}] {line}"
                if not line.endswith("\n"):
                    rendered += "\n"
                # A limited parent console (cp1252 on Windows CI) cannot print
                # every character emitted by a UTF-8 child. Keep the line and
                # escape only characters that console cannot encode.
                encoding = getattr(stream, "encoding", None)
                if encoding:
                    rendered = rendered.encode(encoding, errors="backslashreplace").decode(encoding)
                stream.write(rendered)
                stream.flush()

    try:
        for index, group in enumerate(groups, 1):
            name = _write_selection(group)
            files.append(name)
            process = subprocess.Popen(
                [sys.executable, "-m", "pytest", f"@{name}", "-q"],
                cwd=REPO_ROOT,
                env=make_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            processes.append(process)
            thread = threading.Thread(target=pump, args=(index, process), daemon=True)
            thread.start()
            pumps.append(thread)
        codes = [process.wait() for process in processes]
        for thread in pumps:
            thread.join()
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            if process.stdout is not None:
                process.stdout.close()
        for name in files:
            Path(name).unlink(missing_ok=True)

    for index, (group, code) in enumerate(zip(groups, codes), 1):
        print(f"[impact-tests] process {index}/{total}: {len(group)} file(s), exit code {code}")
    return next((code for code in codes if code != 0), 0)


def _jobs(value: str) -> int:
    """``--jobs`` takes a count or ``auto`` (this machine's CPUs, at most four)."""
    if value == "auto":
        return max(1, min(4, os.cpu_count() or 1))
    try:
        count = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"--jobs takes a number or 'auto', got {value!r}"
        ) from None
    if count < 1:
        raise argparse.ArgumentTypeError(f"--jobs must be at least 1, got {count}")
    return count


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--jobs",
        type=_jobs,
        default=1,
        help="run the selection as this many pytest processes at once (default 1), or 'auto'",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)  # a bad flag fails before any import or git call
    # The same resolution blast_radius uses, imported rather than restated: two gates that
    # disagree about what the diff is would report on two different pull requests.
    from core.gates.blast_radius import _resolve_diff_and_changed

    from interfaces.cli.ci_gate import _isolated_test_env

    base_ref = os.environ.get("DREAM_STUDIO_BASE_REF")
    github_base = os.environ.get("GITHUB_BASE_REF")
    if github_base and not base_ref:
        base_ref = f"origin/{github_base}"
    if not base_ref:
        base_ref = "origin/main"

    _diff, changed = _resolve_diff_and_changed(REPO_ROOT, base_ref)
    selection = select_tests(changed, REPO_ROOT)

    print(
        f"[impact-tests] {len(selection['changed_files'])} changed file(s) -> "
        f"{len(selection['dependent_tests'])} dependent test file(s) + "
        f"{len(selection['sweep_tests'])} sweep + {len(selection['always_run'])} always + "
        f"{len(selection['rule_enforcement_tests'])} rule-enforcement"
        f" = {len(selection['tests'])} to run (overlaps counted once)"
    )
    for path in selection["tests"]:
        why = "+".join(
            k
            for k, v in (
                ("impact", selection["dependent_tests"]),
                ("sweep", selection["sweep_tests"]),
                ("always", selection["always_run"]),
                ("rule-enforcement", selection["rule_enforcement_tests"]),
            )
            if path in v
        )
        print(f"    {why:18s} {path}")
    truncated = selection.get("import_graph_truncated_test_count", 0)
    if truncated:
        print(
            f"    [import-graph] {truncated} real dependent test file(s) sit beyond the "
            "depth bound and were NOT selected -- see IMPORT_GRAPH_MAX_DEPTH in "
            "core/gates/blast_radius.py"
        )
    sys.stdout.flush()

    if args.jobs > 1:
        returncode = run_pytest_parallel(selection["tests"], args.jobs, _isolated_test_env)
    else:
        returncode = run_pytest(selection["tests"], env=_isolated_test_env())
    if returncode != 0:
        print()
        print("=" * 70)
        print("IMPACT-TESTS GATE: a test the blast-radius gate selected has failed")
        print("=" * 70)
        print("These are the tests this change set reaches. Until now pr-smoke printed")
        print("this list and ran a fixed ten files instead.")
        print("=" * 70)
    return returncode


if __name__ == "__main__":
    sys.exit(main())
