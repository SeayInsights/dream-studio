"""Every test file a gate manifest names must exist.

Three times in one day a manifest pointed at a file an earlier cull had deleted:

  canonical/workflows/pre-push.yaml  4 dead entries in `pin-tests`, so pytest
                                      errored on a missing path and the gate
                                      failed before running anything
  .github/workflows/ci.yml            test_gate_fixture_resurrection.py in the
                                      focused smoke list, deleted in 3b2dc373
  canonical/policies/review_checks.yaml  six checks naming evals that had been
                                      removed on purpose

The shape is always the same: a cull removes the thing and leaves the reference,
and nothing reads the reference until a push is already blocked by it. The cost
is not the broken gate -- it is that the gate fails for a reason unrelated to the
change being pushed, so whoever hits it learns nothing about their own work.

This is deliberately cheap and structural: it resolves paths, runs no tests, and
checks BOTH manifests, because fixing one at a time is what let this recur.
"""

from __future__ import annotations

import fnmatch
import re
import shlex
from collections.abc import Sequence
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
PRE_PUSH = REPO_ROOT / "canonical" / "policies" / "pre-push.yaml"
CI = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def test_harness_gate_manifest_is_under_policies(tmp_path):
    from core.gates.pre_push import DEFAULT_MANIFEST, load_manifest
    from core.projects.standards import GATE_MANIFEST_PATHS, gate_manifest_for

    assert DEFAULT_MANIFEST == PRE_PUSH
    assert PRE_PUSH.is_file()
    assert not (REPO_ROOT / "canonical" / "workflows" / "pre-push.yaml").exists()
    assert load_manifest() == yaml.safe_load(PRE_PUSH.read_text(encoding="utf-8"))
    assert ("canonical", "policies", "pre-push.yaml") in GATE_MANIFEST_PATHS
    assert ("canonical", "workflows", "pre-push.yaml") not in GATE_MANIFEST_PATHS

    policy = tmp_path / "canonical" / "policies" / "pre-push.yaml"
    policy.parent.mkdir(parents=True)
    policy.write_text("gates: []\n", encoding="utf-8")
    legacy = tmp_path / "canonical" / "workflows" / "pre-push.yaml"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("gates: [legacy]\n", encoding="utf-8")
    resolved, error = gate_manifest_for(tmp_path)
    assert error is None
    assert resolved == policy


def _named_test_paths(text: str) -> list[str]:
    """Every tests/... path token in a blob of manifest text."""
    out = []
    for token in text.replace(",", " ").split():
        token = token.strip("\"'")
        if token.startswith("tests/") and token.endswith(".py"):
            out.append(token)
    return out


def test_pre_push_manifest_names_only_files_that_exist():
    gates = yaml.safe_load(PRE_PUSH.read_text(encoding="utf-8"))["gates"]
    missing = []
    for gate in gates:
        for token in gate.get("command") or []:
            token = str(token)
            if token.startswith("tests/") and token.endswith(".py"):
                if not (REPO_ROOT / token).is_file():
                    missing.append(f"{gate['id']}: {token}")
    assert not missing, (
        "pre-push gates name test files that do not exist, so the gate fails before it"
        " runs anything:\n  " + "\n  ".join(missing)
    )


def test_ci_workflow_names_only_files_that_exist():
    missing = [
        token
        for token in _named_test_paths(CI.read_text(encoding="utf-8"))
        if not (REPO_ROOT / token).is_file()
    ]
    assert not missing, (
        "ci.yml names test files that do not exist, so the step fails on a missing path"
        " rather than on the change being tested:\n  " + "\n  ".join(sorted(set(missing)))
    )


def test_every_pre_push_gate_command_resolves():
    """A gate naming a module nobody wrote is the same defect one layer up, and it
    is how four review lanes shipped claiming detectors that did not exist."""
    import importlib

    gates = yaml.safe_load(PRE_PUSH.read_text(encoding="utf-8"))["gates"]
    broken = []
    for gate in gates:
        command = [str(c) for c in (gate.get("command") or [])]
        if "-m" in command:
            module = command[command.index("-m") + 1]
            try:
                importlib.import_module(module)
            except Exception as exc:  # noqa: BLE001 - any import failure is the finding
                broken.append(f"{gate['id']}: {module} ({type(exc).__name__})")
        elif len(command) > 1 and command[1].endswith(".py"):
            if not (REPO_ROOT / command[1]).is_file():
                broken.append(f"{gate['id']}: {command[1]} (missing file)")
    assert not broken, "pre-push gates whose command does not resolve:\n  " + "\n  ".join(broken)


READINESS_TEST = "tests/unit/test_repo_publication_readiness.py"

# pytest options that take a value in the next argument (or after "=")
_OPTIONS_WITH_A_VALUE = frozenset(
    {
        "-k",
        "-m",
        "-p",
        "-c",
        "-o",
        "-n",
        "-W",
        "--deselect",
        "--ignore",
        "--ignore-glob",
        "--rootdir",
        "--confcutdir",
        "--basetemp",
        "--junitxml",
        "--durations",
        "--maxfail",
        "--tb",
        "--cov",
        "--cov-report",
        "--import-mode",
        "--log-level",
        "--override-ini",
        "--capture",
        "--color",
    }
)
# options after which pytest does not run the tests it was given
_OPTIONS_THAT_RUN_NOTHING = frozenset(
    {
        "--collect-only",
        "--co",
        "-h",
        "--help",
        "--version",
        "--fixtures",
        "--markers",
        "--setup-plan",
    }
)
# options that choose which of the given tests run: a pin cannot rely on a run that has them
_OPTIONS_THAT_SELECT = frozenset({"-k", "-m", "--lf", "--last-failed", "--sw", "--stepwise"})
_FALSY = frozenset({"false", "exit", "return", "test", "[", "[[", "!"})


def _simple_commands(script: str) -> list[tuple[list[str], str, str]]:
    """(argv, operator before it, operator after it) of each simple command in a shell script.

    A newline ends a statement like `;` does; a `\\` at a line end joins the lines; a comment is
    not a command. A script that does not parse (an open quote) runs nothing the test can name."""
    tokens: list[str] = []
    for line in re.sub(r"\\\r?\n", " ", script).splitlines():
        lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = "#"
        try:
            tokens.extend(list(lexer) + [";"])
        except ValueError:
            return []
    commands: list[tuple[list[str], str, str]] = []
    argv: list[str] = []
    before = ""
    for token in tokens:
        if token in {"&&", "||", "|", "&", ";"}:
            if argv:
                commands.append((argv, before, token))
            elif commands and token != ";":
                commands[-1] = (commands[-1][0], commands[-1][1], token)
            argv, before = [], token
        else:
            argv.append(token)
    return commands


def _pytest_arguments(argv: Sequence[str]) -> list[str] | None:
    """The arguments of a command that runs pytest (pytest, python -m pytest, py -3 -m pytest),
    or None when it is any other command."""
    words = list(argv)
    while words and re.fullmatch(r"[A-Za-z_]\w*=.*", words[0]):
        words.pop(0)
    if not words:
        return None
    exe = re.sub(r"\.exe$", "", words[0].replace("\\", "/").rsplit("/", 1)[-1].lower())
    if exe in {"pytest", "py.test"}:
        return words[1:]
    if re.fullmatch(r"python[\d.]*|py", exe) and "-m" in words[1:]:
        at = words.index("-m", 1)
        if at + 1 < len(words) and words[at + 1] == "pytest":
            return words[at + 2 :]
    return None


def _excludes(value: str, test_path: str) -> bool:
    value = value.replace("\\", "/").removeprefix("./")
    return (
        value == test_path
        or value.startswith(test_path)
        or test_path.startswith(value.rstrip("/") + "/")
        or fnmatch.fnmatch(test_path, value)
        or fnmatch.fnmatch(test_path.rsplit("/", 1)[-1], value)
    )


def _pytest_runs_file(arguments: Sequence[str], test_path: str) -> bool:
    """True when these pytest arguments run every test in the file: it is a positional argument,
    and no option stops the run, filters it, or excludes the file."""
    positional: list[str] = []
    index = 0
    while index < len(arguments):
        token = arguments[index]
        index += 1
        if not token.startswith("-") or token == "-":
            positional.append(token.removeprefix("./"))
            continue
        option, equals, value = token.partition("=")
        if option in _OPTIONS_WITH_A_VALUE and not equals and index < len(arguments):
            value = arguments[index]
            index += 1
        if option in _OPTIONS_THAT_RUN_NOTHING or option in _OPTIONS_THAT_SELECT:
            return False
        if option in {"--deselect", "--ignore", "--ignore-glob"} and _excludes(value, test_path):
            return False
        if option in {"-o", "--override-ini"} and value.startswith(
            ("addopts", "testpaths", "python_files")
        ):
            return False
    return test_path in positional


def _script_runs_file(script: str, test_path: str) -> bool:
    """True when the script runs pytest on the file and its failure fails the script."""
    commands = _simple_commands(script)
    for index, (argv, _, after) in enumerate(commands):
        arguments = _pytest_arguments(argv)
        if arguments is None or not _pytest_runs_file(arguments, test_path):
            continue
        if after in {"||", "|", "&"}:  # the failure is swallowed, or the run is backgrounded
            continue
        reachable, at = True, index
        while commands[at][1] == "&&":
            at -= 1
            reachable = reachable and not _is_falsy(commands[at][0])
        if reachable and commands[at][1] not in {"||", "|", "&"}:
            return True
    return False


def _is_falsy(argv: Sequence[str]) -> bool:
    words = [word for word in argv if not re.fullmatch(r"[A-Za-z_]\w*=.*", word)]
    return bool(words) and words[0] in _FALSY


def _carries_addopts(*scopes: object) -> bool:
    return any(
        isinstance(scope, dict) and "PYTEST_ADDOPTS" in (scope.get("env") or {}) for scope in scopes
    )


def _job_runs_test(ci_text: str, job: str, test_path: str) -> bool:
    """True when a pull request runs the file in this job: a step whose command passes the
    file to pytest unconditionally, in a job and workflow that do not skip, mask or redirect it.

    A search of the raw file text is satisfied by a YAML comment, a `name:`, another job, an
    `if: false`, an `echo`, a `--deselect`, or a `|| true`; only a command the job executes and
    whose failure fails the job is a pin."""
    workflow = yaml.safe_load(ci_text) or {}
    triggers = workflow.get("on", workflow.get(True))  # YAML 1.1 reads a bare `on:` as True
    if "pull_request" not in (triggers if isinstance(triggers, (dict, list)) else [triggers]):
        return False
    spec = (workflow.get("jobs") or {}).get(job)
    if not isinstance(spec, dict) or any(
        key in spec for key in ("if", "continue-on-error", "defaults")
    ):
        return False
    if _carries_addopts(workflow, spec):
        return False
    for step in spec.get("steps") or []:
        if not isinstance(step, dict) or not step.get("run"):
            continue
        if any(key in step for key in ("if", "continue-on-error", "working-directory")):
            continue
        if step.get("shell") not in (None, "bash", "sh") or _carries_addopts(step):
            continue
        if _script_runs_file(str(step["run"]), test_path):
            return True
    return False


def _gate_runs_test(gate: dict, test_path: str) -> bool:
    arguments = _pytest_arguments([str(token) for token in gate.get("command") or []])
    return (
        gate.get("tier", "blocking") == "blocking"
        and arguments is not None
        and not _carries_addopts(gate)
        and _pytest_runs_file(arguments, test_path)
    )


def test_publication_readiness_is_in_a_gate_set():
    """The check that says whether the public repository is safe to publish ran in no gate
    set, and main runs no full suite, so it went red on placeholder paths and nobody knew
    (DEF-22). It must be run by a blocking pre-push gate (and, below, by pr-smoke): named as
    a pytest argument, not merely present in the command or excluded by an option."""
    assert (REPO_ROOT / READINESS_TEST).is_file()

    gates = yaml.safe_load(PRE_PUSH.read_text(encoding="utf-8"))["gates"]
    carriers = [gate["id"] for gate in gates if _gate_runs_test(gate, READINESS_TEST)]
    assert carriers, f"no blocking pre-push gate runs {READINESS_TEST}"

    def gate(*extra: str, tier: str = "blocking", env: dict | None = None) -> dict:
        command = ["py", "-m", "pytest", "tests/unit/test_a.py", *extra, "-q"]
        return {"id": "g", "tier": tier, "command": command, **({"env": env} if env else {})}

    pin = READINESS_TEST
    assert _gate_runs_test(gate(pin), pin)
    for name, planted in {
        "advisory tier": gate(pin, tier="advisory"),
        "only named by --deselect": gate("--deselect", pin),
        "deselect with =": gate(f"--deselect={pin}::test_a", pin),
        "ignored": gate(f"--ignore={pin}", pin),
        "ignored by glob": gate("--ignore-glob=*publication*", pin),
        "ignored as its directory": gate("--ignore=tests/unit", pin),
        "filtered by -k": gate("-k", "nothing", pin),
        "collect only": gate("--collect-only", pin),
        "addopts in env": gate(pin, env={"PYTEST_ADDOPTS": f"--deselect {pin}"}),
        "not an argument at all": {"id": "g", "command": ["py", "-m", "pytest", "-q"]},
        "echoed": {"id": "g", "command": ["echo", pin]},
        "a longer path": gate(pin + "_old"),
    }.items():
        assert not _gate_runs_test(planted, pin), name


def test_publication_readiness_pin_is_in_the_pr_smoke_job_command():
    """The pin must be a pytest argument of an unconditional pr-smoke step, not text anywhere in
    ci.yml.

    The first form of this check searched the whole file for the path, so a comment, a step's
    name, or a different job (one that never runs on a pull request) kept it green after the step
    that runs the readiness check was deleted; the second matched the path as text in a `run`
    command, which `if: false`, `echo`, `--deselect` and `|| true` all satisfy. The pin is read
    from the parsed workflow, the parsed command, and the conditions around both."""
    assert _job_runs_test(
        CI.read_text(encoding="utf-8"), "pr-smoke", READINESS_TEST
    ), f"no unconditional step of the ci.yml pr-smoke job runs {READINESS_TEST}"

    pin = READINESS_TEST

    def workflow(
        run: str, *, step: dict | None = None, job: dict | None = None, name: str = "pr-smoke"
    ) -> str:
        spec = {
            "name": "wf",
            "on": {"pull_request": {"branches": ["main"]}},
            "jobs": {
                name: {
                    "runs-on": "ubuntu-latest",
                    **(job or {}),
                    "steps": [{"name": "smoke", "run": run, **(step or {})}],
                }
            },
        }
        return yaml.safe_dump(spec)

    def runs(run: str, **kwargs) -> bool:
        return _job_runs_test(workflow(run, **kwargs), "pr-smoke", pin)

    for run in (
        f"python -m pytest tests/evals {pin} -q",
        f"python -m pytest {pin}",
        f"pytest -q {pin} tests/evals",
        f"py -3.12 -m pytest ./{pin}",
        f"cd rust && python -m pytest {pin} -q",
        f"python -m pip install -r r.txt\npython -m pytest {pin}\n",
        f"python -m pytest {pin} -q && echo done",
        f"PYTHONUTF8=1 python -m pytest {pin} --tb=short",
        f"python -m pytest \\\n  tests/evals \\\n  {pin} -q",
    ):
        assert runs(run), run
    # the same, with the real workflow's triggers spelled the way GitHub's YAML spells them
    assert _job_runs_test(
        f"on:\n  pull_request:\n  push:\njobs:\n  pr-smoke:\n    steps:\n      - run: pytest {pin}\n",
        "pr-smoke",
        pin,
    )

    for why, run in {
        "a comment in the command": f"# {pin}\npython -m pytest tests/evals -q",
        "a trailing comment": f"python -m pytest tests/evals -q # {pin}",
        "echo": f"echo {pin}",
        "echo of the path beside a pytest run": f"python -m pytest tests/evals && echo {pin}",
        "--deselect": f"python -m pytest tests/evals --deselect {pin} -q",
        "--deselect and the path": f"python -m pytest {pin} --deselect {pin}::test_a",
        "--deselect=": f"python -m pytest {pin} --deselect={pin}",
        "--ignore": f"python -m pytest {pin} --ignore {pin}",
        "--ignore of its directory": f"python -m pytest {pin} --ignore=tests/unit",
        "-k filter": f"python -m pytest {pin} -k nothing",
        "-m filter": f"python -m pytest {pin} -m 'not slow'",
        "collect only": f"python -m pytest {pin} --collect-only",
        "addopts": f"python -m pytest {pin} -o addopts='--deselect {pin}'",
        "false &&": f"false && python -m pytest {pin}",
        "exit 0 &&": f"exit 0 && python -m pytest {pin}",
        "test &&": f"[ -z x ] && python -m pytest {pin}",
        "|| before": f"false || python -m pytest {pin}",
        "|| true after": f"python -m pytest {pin} || true",
        "piped": f"python -m pytest {pin} | cat",
        "backgrounded": f"python -m pytest {pin} &",
        "negated": f"! python -m pytest {pin}",
        "if-then in the script": f"if false; then python -m pytest {pin}; fi",
        "subshell": f"( python -m pytest {pin} )",
        "node of the file only": f"python -m pytest {pin}::test_a",
        "a longer path": f"python -m pytest {pin}_old -q",
        "another tool": f"python -m ruff {pin}",
        "an unterminated quote": f"python -m pytest {pin} -q '",
    }.items():
        assert not runs(run), why

    run = f"python -m pytest {pin} -q"
    for why, kwargs in {
        "if: false": {"step": {"if": False}},
        "if: ${{ false }}": {"step": {"if": "${{ false }}"}},
        "step if on the matrix": {"step": {"if": "matrix.os == 'ubuntu-latest'"}},
        "step continue-on-error": {"step": {"continue-on-error": True}},
        "step working-directory": {"step": {"working-directory": "docs"}},
        "step shell python": {"step": {"shell": "python {0}"}},
        "step env addopts": {"step": {"env": {"PYTEST_ADDOPTS": f"--deselect {pin}"}}},
        "job if: false": {"job": {"if": False}},
        "job if: ${{ false }}": {"job": {"if": "${{ false }}"}},
        "job continue-on-error": {"job": {"continue-on-error": True}},
        "job defaults": {"job": {"defaults": {"run": {"working-directory": "docs"}}}},
        "job env addopts": {"job": {"env": {"PYTEST_ADDOPTS": "--co"}}},
        "a different job": {"name": "nightly"},
        "named by the step only": {"step": {"name": pin, "run": "python -m pytest tests/evals"}},
    }.items():
        assert not runs(run, **kwargs), why
    assert runs(run, job={"timeout-minutes": 90, "strategy": {"fail-fast": False}})
    # a workflow that no pull request triggers
    never = yaml.safe_dump({"on": {"push": {}}, "jobs": {"pr-smoke": {"steps": [{"run": run}]}}})
    assert not _job_runs_test(never, "pr-smoke", pin)
    # a workflow-level PYTEST_ADDOPTS
    wide = yaml.safe_load(workflow(run))
    wide["env"] = {"PYTEST_ADDOPTS": f"--deselect {pin}"}
    assert not _job_runs_test(yaml.safe_dump(wide), "pr-smoke", pin)


RUST_ENV_GUARD_TEST = "tests/unit/test_rust_tests_clean_env.py"


def test_the_rust_tests_clean_environment_guard_is_in_a_gate_set():
    """rust/README.md says this guard fails the build, and it was named by no gate, so nothing
    ran it on a push or in CI. It must be named by a blocking pre-push gate AND by pr-smoke."""
    assert (REPO_ROOT / RUST_ENV_GUARD_TEST).is_file()

    gates = yaml.safe_load(PRE_PUSH.read_text(encoding="utf-8"))["gates"]
    carriers = [
        gate["id"]
        for gate in gates
        if RUST_ENV_GUARD_TEST in [str(token) for token in gate.get("command") or []]
        and gate.get("tier", "blocking") == "blocking"
    ]
    assert carriers, f"no blocking pre-push gate runs {RUST_ENV_GUARD_TEST}"
    assert RUST_ENV_GUARD_TEST in _named_test_paths(
        CI.read_text(encoding="utf-8")
    ), f"ci.yml pr-smoke does not run {RUST_ENV_GUARD_TEST}"


DOCS_PATH_GUARD = "tests/unit/test_docs_name_only_existing_paths.py"


def _carriers_in(pre_push_text: str, test_path: str) -> list[str]:
    """The blocking pre-push gates whose command names ``test_path``."""
    gates = yaml.safe_load(pre_push_text)["gates"]
    return [
        gate["id"]
        for gate in gates
        if test_path in [str(token) for token in gate.get("command") or []]
        and gate.get("tier", "blocking") == "blocking"
    ]


def _assert_in_a_gate_set(test_path: str) -> None:
    assert (REPO_ROOT / test_path).is_file()
    assert _carriers_in(
        PRE_PUSH.read_text(encoding="utf-8"), test_path
    ), f"no blocking pre-push gate runs {test_path}"
    assert test_path in _named_test_paths(
        CI.read_text(encoding="utf-8")
    ), f"ci.yml pr-smoke does not run {test_path}"


def test_the_docs_path_guard_is_in_a_gate_set():
    """The guard that fails when a document names a path that is not in the tree ran only in the
    full suite, so a push that left a stale mention found out after merge (DEF-25). Like the
    publication-readiness check it must be named by a blocking pre-push gate AND by pr-smoke."""
    _assert_in_a_gate_set(DOCS_PATH_GUARD)


FINDINGS_DOCS_GUARD = "tests/unit/test_findings_docs_match_code.py"


def test_the_findings_docs_guard_is_in_a_gate_set():
    """The guard that fails when a document says code runs, writes or exists and it does not was
    in no gate and no workflow (DEF-78), so every claim it checks could drift back. It must be
    named by a blocking pre-push gate AND by pr-smoke, as its sibling the path guard is."""
    _assert_in_a_gate_set(FINDINGS_DOCS_GUARD)


def test_a_gate_set_without_the_findings_docs_guard_is_found():
    """The check above is not a tautology: the manifest text with the guard taken out has no
    carrier, and the workflow text with it taken out does not name it."""
    pre_push = PRE_PUSH.read_text(encoding="utf-8")
    assert _carriers_in(pre_push, FINDINGS_DOCS_GUARD)
    without = "\n".join(
        line for line in pre_push.splitlines() if FINDINGS_DOCS_GUARD not in line.split("#")[0]
    )
    assert _carriers_in(without, FINDINGS_DOCS_GUARD) == []
    ci = CI.read_text(encoding="utf-8")
    assert FINDINGS_DOCS_GUARD in _named_test_paths(ci)
    assert FINDINGS_DOCS_GUARD not in _named_test_paths(ci.replace(FINDINGS_DOCS_GUARD, ""))


def _gate_module_is_referenced(module: str, texts: dict[str, str]) -> bool:
    """True when anything outside the module itself and the tests names it: a manifest
    or workflow command, a `core.gates.<m>` import, a path, or a sibling import."""
    import re

    pattern = re.compile(
        rf"core[./]gates[./]{module}\b"
        rf"|from core\.gates import[^\n]*\b{module}\b"
        rf"|from \. import[^\n]*\b{module}\b"
        rf"|from \.{module} import"
    )
    own = f"core/gates/{module}.py"
    return any(pattern.search(text) for path, text in texts.items() if path != own)


def _non_test_sources() -> dict[str, str]:
    import subprocess

    tracked = subprocess.run(
        ["git", "ls-files"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=REPO_ROOT,
        timeout=60,
        check=True,
    ).stdout.splitlines()
    suffixes = (".py", ".yaml", ".yml", ".toml", ".json")
    return {
        path: (REPO_ROOT / path).read_text(encoding="utf-8", errors="replace")
        for path in tracked
        if path.endswith(suffixes)
        and not path.startswith("tests/")
        and (REPO_ROOT / path).is_file()
    }


def test_revert_commit_format_guard_is_wired_or_deleted():
    """core/gates/revert_commit_format.py was wired as the `revert-format` pre-push gate
    (R5, #575) and the gate was removed on purpose with twelve other bookkeeping gates
    (#752), leaving the module and a test that only called it: a check wired to nothing.
    The rule is not wanted, so the module is deleted. The general form is the guard: a
    module in core/gates that no manifest, workflow or importer names is a gate that
    runs nowhere, and it fails here rather than waiting to be found."""
    assert not (REPO_ROOT / "core" / "gates" / "revert_commit_format.py").exists()
    assert "revert_commit_format" not in PRE_PUSH.read_text(encoding="utf-8")

    texts = _non_test_sources()
    orphans = sorted(
        path.stem
        for path in (REPO_ROOT / "core" / "gates").glob("*.py")
        if path.stem != "__init__" and not _gate_module_is_referenced(path.stem, texts)
    )
    assert not orphans, (
        "core/gates modules that no manifest, workflow or importer names, so nothing"
        " runs them:\n  " + "\n  ".join(orphans) + "\nWire each into"
        " canonical/policies/pre-push.yaml or delete it with its test."
    )


def _never(condition: object) -> bool:
    """``if: false``, ``if: ${{ false }}``, ``if: 0``: a condition that can never be true."""
    return str(condition).strip().removeprefix("${{").removesuffix("}}").strip().lower() in {
        "false",
        "0",
        "''",
        '""',
    }


def _live_commands(ci: dict, job: str) -> list[str]:
    """The ``run`` commands of one job that can really run: a job or a step with a condition that is
    never true, or with ``continue-on-error``, is not a check."""
    spec = ci["jobs"][job]
    if _never(spec.get("if", True)) or spec.get("continue-on-error") is True:
        return []
    return [
        str(step.get("run", ""))
        for step in spec.get("steps", [])
        if not _never(step.get("if", True)) and step.get("continue-on-error") is not True
    ]


def _inventory_wiring_problems(ci: dict, manifest: dict) -> list[str]:
    out = []
    live = _live_commands(ci, "pr-smoke")
    if not any(c.strip() == "python -m core.gates.python_inventory" for c in live):
        out.append("pr-smoke has no live step that runs python -m core.gates.python_inventory")
    if not any(
        "python -m pytest" in c and "tests/unit/test_python_inventory.py" in c for c in live
    ):
        out.append("pr-smoke has no live step that runs tests/unit/test_python_inventory.py")
    gates = {g["id"]: g for g in manifest["gates"]}
    gate = gates.get("python-inventory")
    if gate is None or "core.gates.python_inventory" not in map(str, gate.get("command", [])):
        out.append("pre-push.yaml has no python-inventory gate that runs the module")
    elif gate.get("tier", "blocking") != "blocking":
        out.append("the python-inventory gate is advisory: a failure would not block a push")
    pins = gates.get("pin-tests")
    if pins is None or "tests/unit/test_python_inventory.py" not in " ".join(
        map(str, pins.get("command", []))
    ):
        out.append("pin-tests does not run tests/unit/test_python_inventory.py")
    return out


def test_python_inventory_gate_runs_in_pr_smoke_and_pre_push():
    """A gate that only the local hook runs is skipped by `--no-verify`: the inventory gate and its test
    are live steps of the pr-smoke job, and a blocking gate of the manifest."""
    import importlib

    ci = yaml.safe_load(CI.read_text(encoding="utf-8"))
    manifest = yaml.safe_load(PRE_PUSH.read_text(encoding="utf-8"))
    assert _inventory_wiring_problems(ci, manifest) == []
    assert (REPO_ROOT / "tests" / "unit" / "test_python_inventory.py").is_file()
    assert importlib.util.find_spec("core.gates.python_inventory") is not None


def test_the_wiring_check_refuses_a_step_that_cannot_run_or_a_gate_that_cannot_block():
    """Mutants of the wiring: each is reported by name, so the check is not satisfied by text that
    sits in the file without running."""
    import copy

    ci = yaml.safe_load(CI.read_text(encoding="utf-8"))
    manifest = yaml.safe_load(PRE_PUSH.read_text(encoding="utf-8"))

    def steps(doc: dict) -> list[dict]:
        return doc["jobs"]["pr-smoke"]["steps"]

    for condition in ("${{ false }}", "false", False, "0"):
        mutant = copy.deepcopy(ci)
        for step in steps(mutant):
            if "core.gates.python_inventory" in str(step.get("run", "")):
                step["if"] = condition
        assert any(
            "no live step" in p for p in _inventory_wiring_problems(mutant, manifest)
        ), condition

    mutant = copy.deepcopy(ci)
    for step in steps(mutant):
        if "test_python_inventory.py" in str(step.get("run", "")):
            step["continue-on-error"] = True
    assert any(
        "tests/unit/test_python_inventory.py" in p
        for p in _inventory_wiring_problems(mutant, manifest)
    )

    mutant = copy.deepcopy(ci)
    mutant["jobs"]["pr-smoke"]["if"] = "${{ false }}"
    assert len(_inventory_wiring_problems(mutant, manifest)) == 2

    # The step moved to another job is not pr-smoke.
    mutant = copy.deepcopy(ci)
    mutant["jobs"]["elsewhere"] = {"steps": steps(mutant)}
    mutant["jobs"]["pr-smoke"]["steps"] = []
    assert len(_inventory_wiring_problems(mutant, manifest)) == 2

    advisory = copy.deepcopy(manifest)
    for gate in advisory["gates"]:
        if gate["id"] == "python-inventory":
            gate["tier"] = "advisory"
    assert any("advisory" in p for p in _inventory_wiring_problems(ci, advisory))


# -- no module builds a sqlite file: URI by hand ----------------------------------------

_FILE_URI = None  # compiled lazily so the module imports nothing at collection time


def _uri_findings(source: str, path: str) -> list[str]:
    """Every place *source* hands SQLite a ``file:`` URI that was not made by ``as_uri()``.

    Chosen so the next spelling nobody has thought of is caught rather than listed.

    1. A string constant (outside a docstring) containing ``file:`` that is not prose (no space
       after the colon) is a hand-built URI, whatever it is then joined to -- including one
       inside SQL text, ``ATTACH 'file:{p}...'``. ``Path.as_uri()`` and ``connect_read_only``
       never leave one in source.
    2. A call that may turn URI handling on -- ``uri=`` anything but False, a ``**`` splat into
       ``connect``, or eight positional arguments to it -- must pass a first argument that is
       PROVABLY escaped: an ``.as_uri()`` call, a constant, an f-string / ``+`` / conditional
       whose every part is provably escaped, or a name assigned only from such expressions. A
       parameter, a subscript, an argument that merely sits beside an ``as_uri()`` that is
       discarded, or a branch that skips it, is unproven and fails.
    3. A string constant that parses as Python and calls ``connect`` (a script run by a
       subprocess) is scanned by the same rules.
    """
    import ast
    import re

    global _FILE_URI
    if _FILE_URI is None:
        _FILE_URI = re.compile(r"\bfile:(?!\s)")

    tree = ast.parse(source)
    found: list[str] = []
    docstrings = {
        id(body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and (body := node.body)
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    }

    def bindings(name: str, scope: ast.AST) -> list[ast.AST | None]:
        """Every value *name* is bound to in *scope*; None stands for an unprovable binding."""
        out: list[ast.AST | None] = []

        def target_has(node: ast.AST) -> bool:
            return any(isinstance(n, ast.Name) and n.id == name for n in ast.walk(node))

        for n in ast.walk(scope):
            if isinstance(n, ast.Assign) and any(target_has(t) for t in n.targets):
                simple = any(isinstance(t, ast.Name) and t.id == name for t in n.targets)
                out.append(n.value if simple else None)
            elif isinstance(n, (ast.AnnAssign, ast.AugAssign)) and target_has(n.target):
                out.append(n.value)
            elif isinstance(n, ast.NamedExpr) and target_has(n.target):
                out.append(n.value)
            elif isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)) and target_has(n.target):
                out.append(None)
            elif isinstance(n, (ast.With, ast.AsyncWith)) and any(
                i.optional_vars is not None and target_has(i.optional_vars) for i in n.items
            ):
                out.append(None)
            elif isinstance(n, ast.ExceptHandler) and n.name == name:
                out.append(None)
            elif isinstance(n, (ast.Import, ast.ImportFrom)) and any(
                (a.asname or a.name.split(".")[0]) == name for a in n.names
            ):
                out.append(None)
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                a = n.args
                every = [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg]
                if any(x is not None and x.arg == name for x in every):
                    out.append(None)
        return out

    def escaped(node: ast.AST | None, scope: ast.AST, active: frozenset[str]) -> bool:
        if node is None:
            return False
        if isinstance(node, ast.Constant):
            return isinstance(node.value, str)
        if isinstance(node, ast.JoinedStr):
            return all(escaped(v, scope, active) for v in node.values)
        if isinstance(node, ast.FormattedValue):
            return escaped(node.value, scope, active)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return escaped(node.left, scope, active) and escaped(node.right, scope, active)
        if isinstance(node, ast.IfExp):
            return escaped(node.body, scope, active) and escaped(node.orelse, scope, active)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "as_uri" and not node.args and not node.keywords:
                return True
            if node.func.attr == "replace":
                return escaped(node.func.value, scope, active) and all(
                    isinstance(a, ast.Constant) for a in node.args
                )
            return False
        if isinstance(node, ast.Name):
            if node.id in active:
                return True  # a name defined in terms of itself adds nothing unescaped
            values = bindings(node.id, scope) or bindings(node.id, tree)
            return bool(values) and all(escaped(v, scope, active | {node.id}) for v in values)
        return False

    def may_enable_uri(call: ast.Call) -> bool:
        keyword = {k.arg: k.value for k in call.keywords}
        uri = keyword.get("uri")
        if uri is not None and not (isinstance(uri, ast.Constant) and uri.value is False):
            return True
        name = (
            call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")
        )
        return name == "connect" and (None in keyword or len(call.args) >= 8)

    def visit(node: ast.AST, scope: ast.AST) -> None:
        where = getattr(scope, "name", "<module>")
        for child in ast.iter_child_nodes(node):
            inner = (
                child
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
                else scope
            )
            if (
                isinstance(child, ast.Constant)
                and isinstance(child.value, str)
                and id(child) not in docstrings
            ):
                if _FILE_URI.search(child.value):
                    found.append(
                        f"{path}:{child.lineno} in {where}() has a 'file:' URI in a string"
                    )
                if "connect" in child.value and "\n" in child.value:
                    try:
                        embedded = ast.parse(child.value)
                    except SyntaxError:
                        embedded = None
                    if embedded is not None:
                        found.extend(
                            f"{finding} [script in a string at line {child.lineno}]"
                            for finding in _uri_findings(child.value, path)
                        )
            if isinstance(child, ast.Call) and may_enable_uri(child):
                first = child.args[0] if child.args else None
                first = first or next(
                    (k.value for k in child.keywords if k.arg == "database"), None
                )
                if isinstance(first, ast.Starred) or not escaped(first, scope, frozenset()):
                    found.append(
                        f"{path}:{child.lineno} in {where}() opens a URI that is not provably"
                        " from as_uri()"
                    )
            visit(child, inner)

    visit(tree, tree)
    return found


#: Each source below is one way to get a path into a SQLite URI that survives no '#' or '%'.
_UNESCAPED_SPELLINGS = {
    "f-string": 'sqlite3.connect(f"file:{p}?mode=ro", uri=True)',
    "as_posix": 'sqlite3.connect(f"file:{Path(p).as_posix()}?mode=ro", uri=True)',
    "concatenation": 'sqlite3.connect("file:" + str(p) + "?mode=ro", uri=True)',
    "percent format": 'sqlite3.connect("file:%s?mode=ro" % p, uri=True)',
    "format": 'sqlite3.connect("file:{}?mode=ro".format(p), uri=True)',
    "named variable": 'uri = f"file:{p}?mode=ro"\nsqlite3.connect(uri, uri=True)',
    "split scheme": 'scheme = "file"\nsqlite3.connect(f"{scheme}:{p}", uri=True)',
    "parameter": "def f(uri):\n    return sqlite3.connect(uri, uri=True)",
    "keyword": 'sqlite3.connect(database=f"{p}?mode=ro", uri=True)',
    "no argument": "sqlite3.connect(uri=True)",
    "other alias": '_sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=2.0)',
    "bare scheme string": 'URI = "file:" + p',
    # the survivors an independent review found
    "uri through a splat": 'kw = {"uri": True}\nsqlite3.connect(raw, **kw)',
    "uri passed positionally": "sqlite3.connect(raw, 5.0, 0, None, True, None, 128, True)",
    "as_uri discarded": "p.as_uri()\nsqlite3.connect(raw, uri=True)",
    "as_uri in one branch": "sqlite3.connect(p.as_uri() if c else raw, uri=True)",
    "as_uri then raw appended": "u = p.as_uri()\nu += raw\nsqlite3.connect(u, uri=True)",
    "as_uri then rebound": "u = p.as_uri()\nu = raw\nsqlite3.connect(u, uri=True)",
    "as_uri beside a raw part": 'sqlite3.connect(f"{p.as_uri()}{raw}", uri=True)',
    "uri in SQL text": "conn.execute(f\"ATTACH 'file:{p}?mode=ro' AS s\")",
    "script with a file: string": (
        "PROBE = \"import sqlite3, sys\\nc = sqlite3.connect('file:' + sys.argv[1], uri=True)\\n\""
    ),
    "script with an unproven argument": (
        'PROBE = "import sqlite3, sys\\nc = sqlite3.connect(sys.argv[1], uri=True)\\n"'
    ),
    "loop variable": "for u in uris:\n    sqlite3.connect(u, uri=True)",
}

_ESCAPED_SPELLINGS = {
    "as_uri inline": 'sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True)',
    "as_uri variable": (
        'def f(p):\n    uri = f"{p.as_uri()}?mode=ro"\n    return sqlite3.connect(uri, uri=True)'
    ),
    "as_uri then a constant": ("u = p.as_uri()\nu += '?mode=ro'\nsqlite3.connect(u, uri=True)"),
    "as_uri with a conditional flag": (
        "flags = 'mode=ro' if x else 'mode=ro&immutable=1'\n"
        "sqlite3.connect(p.as_uri() + '?' + flags, uri=True)"
    ),
    "as_uri edited by replace": "sqlite3.connect(p.as_uri().replace('//', '////', 1), uri=True)",
    "script that escapes": (
        'PROBE = "import sqlite3, sys\\nfrom pathlib import Path\\n'
        "db = Path(sys.argv[1])\\nc = sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)\\n\""
    ),
    "no uri": "sqlite3.connect(path)",
    "uri off": "sqlite3.connect(path, uri=False)",
    "a prose string": 'MSG = "the file: is missing"',
    "a prose f-string": 'MSG = f"{n}\\nFile: {p}"',
    "a leading prose word": 'MSG = "file: the path"',
    "a docstring": 'def f():\n    """Opens file:... URIs."""\n',
    "an unrelated connect": "sock.connect(addr)",
}


def test_the_scan_catches_every_spelling_of_a_hand_built_uri() -> None:
    """The scan itself: each way to assemble the URI is refused, each escaped way allowed."""
    for name, source in _UNESCAPED_SPELLINGS.items():
        assert _uri_findings(source, "x.py"), f"the scan let a {name} URI through"
    for name, source in _ESCAPED_SPELLINGS.items():
        assert not _uri_findings(source, "x.py"), f"the scan refused an escaped {name}"


def test_no_module_builds_a_sqlite_file_uri_by_hand() -> None:
    """Every production SQLite URI comes from ``Path.as_uri()`` -- the escaped spelling.

    23 readers built ``file:{path}?mode=ro`` from the path as written, and DEF-20 found it
    only because it fixed two of them. A ``#`` in the home directory ends the path there
    (the reader opens a different, empty database and judges "nothing recorded"), and a
    ``%41`` means ``A`` (the open fails). ``core.config.sqlite_readonly.connect_read_only``
    is the one function that opens the authority read-only; this refuses a hand-built URI
    anywhere in shipped source, whatever it is joined from.
    """
    findings: list[str] = []
    for path, text in _non_test_sources().items():
        if not path.endswith(".py"):
            continue
        findings.extend(_uri_findings(text, path))
    assert not findings, (
        "a SQLite file: URI built by hand (a '#' or '%' in the path breaks it); open the"
        " database with core.config.sqlite_readonly.connect_read_only, or build the URI"
        " from Path.as_uri():\n  " + "\n  ".join(sorted(findings))
    )
