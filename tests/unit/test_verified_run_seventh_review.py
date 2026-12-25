"""Regression tests for the defects the seventh independent review reproduced (work orders ee9f8328, 77a27fa9, cf5bd412,
0db2a9e5, e35ea1de).

Each test states the defect it closes. They are kept apart from the module tests so the review's findings can be read
as a set. G-numbers are the review's own finding numbers. Nothing here needs Docker: the unit conftest runs checks on
the host, and the container boundary itself is the install check's (``tests/install_checks``); the tests of
``protected_checks`` below use a recording stand-in for the ``docker`` command and say so.
"""

from __future__ import annotations

import json
import os
import shlex
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.verified_runs import (
    check_runner,
    duplicates,
    isolation,
    owner as owner_module,
    property_checks,
)
from core.verified_runs import protected_checks, session, wsl_checks
from core.verified_runs.check_runner import (
    _judge,
    changed_scorer_paths,
    pytest_argv,
    pytest_outcome,
)
from core.verified_runs.contract import (
    Behavior,
    Contract,
    PlanCheck,
    Property,
    find_test,
    pytest_node_id,
)
from core.verified_runs.duplicates import DuplicateReport, Registry, check_duplicates
from core.verified_runs.evidence import (
    GENESIS,
    EvidenceStore,
    _canonical,
    _entry_hash,
    read_record,
    verify_chain,
)
from core.verified_runs.isolation import (
    IsolationError,
    PromotionRefused,
    PromotionRequest,
    _restore_holder,
    capture,
    create_run_workspace,
    promote,
)
from core.verified_runs.owner import OwnerActionRefused, promote_recorded, record_path
from core.verified_runs.protected_checks import (
    IsolationUnavailable,
    _container_argv,
    links_in,
    preflight_isolation,
    run_isolated,
)
from core.verified_runs.providers.base import PROVIDER_ENV, RunOutcome, Usage
from core.verified_runs.pyfunctions import (
    ChangeSet,
    decode_source,
    extract_functions,
    read_source,
    source_encoding,
)
from core.verified_runs.receipts import ProtectedReceipts
from core.verified_runs.review import LIMITS, build_view
from core.verified_runs.session import CheckSpec, TaskSpec, run_verified_task
from core.verified_runs.spend import SpendEntry, entry_from_usage, totals
from core.verified_runs.task_loop import TaskBudget, _over
from interfaces.cli.commands import verified_run as cmd
from tests.unit.test_verified_run_cli import parse
from tests.unit.test_verified_run_fourth_review import (
    ADD_CHECK,
    ADD_GOOD,
    CONTRACT,
    TEST_ADD,
    Scripted,
    git,
    make_target,
    run,
)

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.delenv(PROVIDER_ENV, raising=False)


def _commit(repo: Path, files: dict[str, str | bytes], message: str = "c") -> str:
    for name, body in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body if isinstance(body, bytes) else body.encode("utf-8"))
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def _run_with(tmp_path: Path, provider, *, target: Path | None = None, **kwargs):
    target = target or make_target(tmp_path)
    home = tmp_path / "home"
    result = run_verified_task(
        target,
        home,
        TaskSpec("write add", checks=[ADD_CHECK], budget=TaskBudget(max_attempts=1)),
        provider,
        registry=Registry(tmp_path / "registry.db"),
        run_id="r1",
        **kwargs,
    )
    return target, home, result


def _gates(result) -> dict[str, str]:
    return {g.name: g.state for g in result.verdict.gates}


def _rewrite(home: Path, run_id: str, edit) -> None:
    path = record_path(home, run_id)
    entries = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    prev, out = GENESIS, []
    for entry in entries:
        edit(entry)
        entry["prev"] = prev
        entry["hash"] = _entry_hash(entry["seq"], entry["kind"], entry["payload"], prev)
        prev = entry["hash"]
        out.append(_canonical(entry))
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


# ---- G1: two promotes of one run overlapped, and the loser put the branch back ------------------------------------


def test_a_failed_restore_leaves_a_branch_that_moved_while_the_merge_ran(tmp_path):
    """G1: the restore after a failed merge reset to the old tip, deleting what another promotion had just landed."""
    repo = make_target(tmp_path)
    old = git(repo, "rev-parse", "HEAD")
    new = _commit(repo, {"landed.txt": "promoted by the other call\n"})
    said = _restore_holder(repo, old)
    assert git(repo, "rev-parse", "HEAD") == new
    assert (repo / "landed.txt").is_file()
    assert "left as it is" in said


def test_a_restore_still_puts_back_a_checkout_the_merge_itself_left_half_done(tmp_path):
    """G1: the guard above must not stop the restore it exists for."""
    repo = make_target(tmp_path)
    tip = git(repo, "rev-parse", "HEAD")
    (repo / "README.md").write_text("half a merge\n", encoding="utf-8")
    assert _restore_holder(repo, tip) == ""
    assert (repo / "README.md").read_text(encoding="utf-8") == "x\n"


def test_two_promotes_of_one_run_do_not_overlap_and_the_second_finds_it_already_promoted(
    tmp_path, monkeypatch
):
    """G1: nothing serialised owner commands, so both read 'not yet promoted' and the second undid the first."""
    target, home, result = run(tmp_path, registry=True)
    assert result.verdict.outcome == "PASS", result.verdict.summary()
    arrived, second_arrived = threading.Event(), threading.Event()
    calls = []
    real = owner_module.promote

    def slow_promote(workspace, cap, request):
        calls.append(threading.current_thread().name)
        if len(calls) == 1:
            arrived.set()
            second_arrived.wait(timeout=1.0)  # a second promote that is not held back arrives here
        else:
            second_arrived.set()
        return real(workspace, cap, request)

    monkeypatch.setattr(owner_module, "promote", slow_promote)
    outcomes: list[object] = []

    def attempt():
        try:
            outcomes.append(promote_recorded(home, "r1", confirmed=True))
        except OwnerActionRefused as exc:
            outcomes.append(exc)

    first = threading.Thread(target=attempt, name="first")
    first.start()
    assert arrived.wait(timeout=10)
    second = threading.Thread(target=attempt, name="second")
    second.start()
    first.join(timeout=30)
    second.join(timeout=30)
    answers = [o for o in outcomes if not isinstance(o, Exception)]
    refused = [o for o in outcomes if isinstance(o, OwnerActionRefused)]
    assert len(answers) == 1 and len(refused) == 1
    assert "already promoted" in str(refused[0])
    assert len(calls) == 1  # the second never reached promote: it waited for the first
    promotions = [
        e for e in read_record(record_path(home, "r1")).entries if e["kind"] == "promotion"
    ]
    assert [e["payload"]["result"] for e in promotions] == ["promoted"]
    assert git(target, "rev-parse", "main") == answers[0].commit


# ---- G2: a pytest config under a name or header the scorer check did not know ------------------------------------


def _scorer_repo(
    tmp_path: Path, base: dict[str, str], head: dict[str, str]
) -> tuple[Path, str, str]:
    repo = make_target(tmp_path, base)
    before = git(repo, "rev-parse", "HEAD")
    after = _commit(repo, head)
    return repo, before, after


@pytest.mark.parametrize(
    "name",
    [".pytest.ini", "pytest.toml", ".pytest.toml", "sub/pytest.ini", "tox.ini", "conftest.py"],
)
def test_every_file_name_pytest_reads_as_configuration_counts_as_a_scorer_change(tmp_path, name):
    """G2: .pytest.ini, pytest.toml and .pytest.toml were not on the list, so a candidate could add a plugin through them."""
    repo, base, head = _scorer_repo(
        tmp_path, {"README.md": "x\n"}, {name: "[pytest]\naddopts = -p forge\n"}
    )
    assert changed_scorer_paths(repo, base, head) == [name]


@pytest.mark.parametrize(
    "text",
    [
        '[tool.pytest.ini_options] # cfg\naddopts = ["-p", "forge"]\n',
        '[ tool . pytest . ini_options ]\naddopts = ["-p", "forge"]\n',
        '[tool]\npytest.ini_options.addopts = ["-p", "forge"]\n',
        '[tool.pytest]\nini_options = { addopts = ["-p", "forge"] }\n',
    ],
)
def test_a_pyproject_that_sets_pytest_options_is_a_scorer_change_however_the_header_is_written(
    tmp_path, text
):
    """G2: only a header line that began '[tool.pytest' and ended ']' was looked for; a trailing comment hid it."""
    base = {"pyproject.toml": '[project]\nname = "x"\n'}
    repo, before, after = _scorer_repo(
        tmp_path, base, {"pyproject.toml": '[project]\nname = "x"\n' + text}
    )
    assert changed_scorer_paths(repo, before, after) == ["pyproject.toml"]


def test_a_pyproject_edit_outside_pytest_settings_and_a_comment_change_are_not_scorer_changes(
    tmp_path,
):
    base = {"pyproject.toml": '[project]\nname = "x"\n[tool.pytest.ini_options]\naddopts = "-q"\n'}
    head = {
        "pyproject.toml": '[project]\nname = "renamed"\n[tool.pytest.ini_options] # same\naddopts = "-q"\n'
    }
    repo, before, after = _scorer_repo(tmp_path, base, head)
    assert changed_scorer_paths(repo, before, after) == []


def test_a_setup_cfg_pytest_section_change_counts_and_an_unrelated_section_does_not(tmp_path):
    base = {"setup.cfg": "[metadata]\nname = x\n[tool:pytest]\naddopts = -q\n"}
    repo = make_target(tmp_path, base)
    before = git(repo, "rev-parse", "HEAD")
    unrelated = _commit(repo, {"setup.cfg": "[metadata]\nname = y\n[tool:pytest]\naddopts = -q\n"})
    assert changed_scorer_paths(repo, before, unrelated) == []
    changed = _commit(
        repo, {"setup.cfg": "[metadata]\nname = y\n[tool:pytest]\naddopts = -p forge\n"}
    )
    assert changed_scorer_paths(repo, unrelated, changed) == ["setup.cfg"]


def test_a_pyproject_that_does_not_parse_counts_as_changed(tmp_path):
    """G2: a file that cannot be read as TOML stands for itself, so any change to it is a scorer change."""
    base = {"pyproject.toml": '[project]\nname = "x"\n'}
    repo, before, after = _scorer_repo(tmp_path, base, {"pyproject.toml": "[project\nname = \n"})
    assert changed_scorer_paths(repo, before, after) == ["pyproject.toml"]


# ---- G3: the duplicate registry is shared by every run ------------------------------------------------------------


def test_check_duplicates_says_unverified_when_the_registry_holds_a_different_commit(tmp_path):
    repo = make_target(tmp_path, {"a.py": "def f():\n    return 1\n"})
    registry = Registry(tmp_path / "registry.db")
    built = registry.refresh(repo, "HEAD").commit
    other = "f" * 40
    report = check_duplicates(registry, ChangeSet(), "r1", expected_commit=other)
    assert report.status == "UNVERIFIED" and "another run rebuilt" in report.detail
    assert check_duplicates(registry, ChangeSet(), "r1", expected_commit=built).status == "CLEAR"
    assert (
        check_duplicates(registry, ChangeSet(), "r1").status == "CLEAR"
    )  # no expectation, as before


def test_a_registry_rebuilt_for_another_repository_mid_run_is_rebuilt_for_this_one_before_the_search(
    tmp_path,
):
    """G3: the run's duplicate gate must be answered for its own base, not for whichever repository indexed last."""
    other = make_target(tmp_path / "elsewhere", {"z.py": "def z():\n    return 0\n"})
    registry = Registry(tmp_path / "registry.db")

    def another_run_indexes_its_repo():
        registry.refresh(other, "HEAD")

    provider = Scripted(on_run=another_run_indexes_its_repo)
    target = make_target(tmp_path)
    home = tmp_path / "home"
    result = run_verified_task(
        target,
        home,
        TaskSpec("write add", checks=[ADD_CHECK], budget=TaskBudget(max_attempts=1)),
        provider,
        registry=registry,
        run_id="r1",
    )
    assert _gates(result)["duplicates"] == "pass", result.verdict.summary()
    assert registry.indexed_commit() == result.workspace.base_commit


# ---- G4: source that is not UTF-8 without a byte-order mark -------------------------------------------------------


def test_python_source_is_decoded_as_python_decodes_it():
    assert "caf\u00e9" in decode_source(b"# -*- coding: latin-1 -*-\n# caf\xe9\n")
    assert decode_source(b"\xef\xbb\xbfx = 1\n") == "x = 1\n"  # a byte-order mark is dropped
    assert decode_source(b"x = '\xc3\xa9'\n") == "x = '\u00e9'\n"
    assert (
        decode_source(b"x = '\xe9'\n") == "x = '\ufffd'\n"
    )  # not valid UTF-8, no cookie: replaced, not raised
    assert (
        source_encoding(b"# coding: latin-1\n") == "iso-8859-1"
    )  # Python's own name for the codec
    assert source_encoding(b"\xef\xbb\xbfx\n") == "utf-8-sig"
    assert (
        decode_source(b"\xef\xbb\xbfx = '\xe9'\n") == "x = '\ufffd'\n"
    )  # a BOM and a bad byte: the BOM still goes


def test_read_source_gives_newlines_as_read_text_does_and_the_encoding_to_write_back(tmp_path):
    path = tmp_path / "m.py"
    path.write_bytes(b"# -*- coding: latin-1 -*-\r\nx = '\xe9'\r\n")
    text, encoding = read_source(path)
    assert "\r" not in text and encoding == "iso-8859-1"
    assert extract_functions("def f():\n    return 1\n", "m.py")


class _Rewriting(Scripted):
    """A provider that, after its normal files, leaves ``app.py`` as these bytes."""

    def __init__(self, app_bytes: bytes):
        super().__init__()
        self.app_bytes = app_bytes

    def run(self, spec, policy, on_event=None, stop_check=None):
        outcome = super().run(spec, policy, on_event, stop_check)
        (spec.workspace / "app.py").write_bytes(self.app_bytes)
        return outcome


@pytest.mark.parametrize(
    "app_bytes",
    [
        b"# -*- coding: latin-1 -*-\n" + ADD_GOOD.encode("utf-8") + b"\n# caf\xe9\n",
        b"\xef\xbb\xbf" + ADD_GOOD.encode("utf-8"),
    ],
    ids=["latin-1 cookie", "utf-8 byte-order mark"],
)
def test_a_file_with_a_coding_cookie_or_a_byte_order_mark_reaches_a_verdict(tmp_path, app_bytes):
    """G4: the cookie file raised UnicodeDecodeError out of the run after the paid attempt; the BOM one was unverified."""
    _, _, result = _run_with(tmp_path, _Rewriting(app_bytes))
    assert result.verdict is not None
    assert _gates(result)["change_analysis"] == "pass"
    assert result.verdict.outcome == "PASS", result.verdict.summary()


def test_mutants_of_a_file_with_a_coding_cookie_are_written_back_in_that_encoding(
    tmp_path, monkeypatch
):
    """G4: every mutant was written as UTF-8, so a latin-1 file reached the tests with its accented text changed."""
    from core.verified_runs import mutation

    workspace = tmp_path / "ws"
    workspace.mkdir()
    original = (
        b'# -*- coding: latin-1 -*-\nNAME = "caf\xe9"\n\n\ndef add(a, b):\n    return a + b\n'
    )
    (workspace / "app.py").write_bytes(original)
    seen: list[bytes] = []

    def record(root, test_ids, timeout_s, **kwargs):
        seen.append((root / "app.py").read_bytes())
        return SimpleNamespace(
            timed_out=False, exit_code=0 if len(seen) == 1 else 1, output_tail=""
        )

    monkeypatch.setattr(mutation, "_run_tests", record)
    result = mutation.measure_effectiveness(workspace, "app.py::add", ["test_app.py::test_add"])
    assert result.status == "effective" and len(seen) > 1
    assert seen[0] == original
    for mutant in seen[1:]:
        assert b"caf\xe9" in mutant and b"\xc3\xa9" not in mutant and mutant != original


# ---- G5: tests that live in a class -------------------------------------------------------------------------------

CLASS_TESTS = (
    "from app import add\n\n\n"
    "class TestAdd:\n"
    "    def test_add_sums(self):\n"
    "        assert add(2, 3) == 5\n"
)


@pytest.mark.parametrize("spelling", ["TestAdd::test_add_sums", "TestAdd.test_add_sums"])
def test_a_class_test_is_found_under_either_spelling_and_with_a_parameter_suffix(spelling):
    """G5: 'Class::name' was split on '.', so it named no test; 'Class.name' was not a pytest node id."""
    assert find_test(CLASS_TESTS, spelling) is not None
    assert find_test(CLASS_TESTS, spelling + "[1-2]") is not None
    assert find_test(CLASS_TESTS, "TestAdd::test_missing") is None
    assert find_test(CLASS_TESTS, "") is None


def test_a_contract_test_id_is_turned_into_the_node_id_pytest_takes():
    assert pytest_node_id("t.py::A.b") == "t.py::A::b"
    assert pytest_node_id("t.py::A::b[1-2]") == "t.py::A::b[1-2]"
    assert pytest_node_id("t.py::A.b[x.y]") == "t.py::A::b[x.y]"
    assert pytest_node_id("t.py::plain") == "t.py::plain"
    assert pytest_node_id("t.py") == "t.py"


@pytest.mark.parametrize(
    "spelling", ["test_app.py::TestAdd::test_add_sums", "test_app.py::TestAdd.test_add_sums"]
)
def test_a_run_whose_contract_names_a_class_test_can_pass(tmp_path, spelling):
    """G5: such a contract was always UNVERIFIED: 'no such test', or pytest exit 4 on the mutation run."""
    provider = Scripted()
    provider.files["test_app.py"] = CLASS_TESTS
    provider.files["studio-contracts.json"] = CONTRACT.replace(
        "test_app.py::test_add_sums", spelling
    )
    _, _, result = _run_with(tmp_path, provider)
    assert result.verdict.outcome == "PASS", result.verdict.summary()


# ---- G6: the documented command, and the flags the CLI requires ---------------------------------------------------


def _documented_start_command() -> list[str]:
    text = (ROOT / "docs" / "verified-runs" / "user-guide.md").read_text(encoding="utf-8")
    block = text.split("## Run one task", 1)[1].split("```")[1]
    joined = block.replace("\\\n", " ")
    words = shlex.split(joined, posix=True)
    assert words[:2] == ["ds", "verified-run"], words[:3]
    return words[1:]


def _real_parser():
    import argparse

    parser = argparse.ArgumentParser()
    cmd.register(parser.add_subparsers(dest="command", required=True))
    return parser


def test_the_command_the_user_guide_shows_for_running_one_task_parses():
    """G6: it omitted --provider, --model and --criterion, all required, so copying it gave a usage error."""
    args = _real_parser().parse_args(_documented_start_command())
    assert args.provider == "claude" and args.model and args.criterion and args.request


@pytest.mark.parametrize("left_out", ["--provider", "--model", "--request", "--repo"])
def test_start_without_a_required_flag_is_refused_by_the_parser(left_out):
    words = _documented_start_command()
    index = words.index(left_out)
    stop = index + 2
    del words[index:stop]
    with pytest.raises(SystemExit):
        _real_parser().parse_args(words)


# ---- G7 and G8: the closing summary line --------------------------------------------------------------------------


def test_a_check_written_with_its_own_quiet_verbose_or_colour_option_keeps_exactly_one_quiet():
    """G7: 'pytest -q ...' became -qq, which prints no summary line, so a passing check was reported as failed."""
    for words in (
        ["-q", "tests"],
        ["tests", "-q"],
        ["-x", "-q", "tests"],
        ["-xq", "tests"],
        ["-qq", "tests"],
    ):
        argv = pytest_argv(*words)
        assert argv.count("-q") == 1 and not any(a.startswith("-qq") for a in argv), argv
        assert "tests" in argv and "--color=no" in argv
    assert "-x" in pytest_argv("-xq", "tests")
    for words in (
        ["--color=yes", "tests"],
        ["--color", "yes", "tests"],
        ["-v", "tests"],
        ["--verbose", "tests"],
    ):
        argv = pytest_argv(*words)
        assert "yes" not in argv and "-v" not in argv and "--verbose" not in argv, argv
        assert argv.count("--color=no") == 1


def test_an_option_value_that_contains_q_or_v_is_left_alone():
    argv = pytest_argv("-k", "not quick and very", "-kqv_x", "-p", "no:cacheprovider", "tests")
    assert "not quick and very" in argv and "-kqv_x" in argv


def test_the_documented_check_syntax_gives_one_quiet_for_a_pytest_command_the_user_wrote():
    spec = cmd.parse_check("unit=pytest -q tests/test_x.py")
    assert spec.argv.count("-q") == 1


def test_pytest_9_subtests_are_counted_apart_from_tests_and_colour_codes_are_ignored():
    """G8: '1 passed, 3 subtests passed in 0.78s' was 'summary line not there'."""
    assert pytest_outcome("1 passed, 3 subtests passed in 0.78s") == {
        "passed": 1,
        "subtests passed": 3,
    }
    assert pytest_outcome("\x1b[32m1 passed\x1b[0m\x1b[32m in 0.05s\x1b[0m") == {"passed": 1}
    assert pytest_outcome("2 failed, 1 passed, 2 subtests failed in 1.00s") == {
        "failed": 2,
        "passed": 1,
        "subtests failed": 2,
    }
    assert pytest_outcome("nothing like a summary") is None


def _ran(tail: str, exit_code: int = 0):
    return SimpleNamespace(exit_code=exit_code, timed_out=False, output_tail=tail)


def test_a_clean_exit_with_failed_subtests_in_the_summary_is_not_a_pass_and_passed_ones_are():
    argv = ["python", "-m", "pytest"]
    passed, _ = _judge(_ran("1 passed, 3 subtests passed in 0.78s"), [], "t", "t", 5.0, argv)
    assert passed
    passed, notes = _judge(_ran("1 passed, 2 subtests failed in 0.78s"), [], "t", "t", 5.0, argv)
    assert not passed and any("failures or errors" in n for n in notes)


# ---- G9: a run that cannot check anything must not start a paid attempt -------------------------------------------


class _Counting(Scripted):
    def __init__(self):
        super().__init__()
        self.calls = 0

    def run(self, spec, policy, on_event=None, stop_check=None):
        self.calls += 1
        return super().run(spec, policy, on_event, stop_check)


def test_a_run_whose_checks_cannot_run_stops_before_any_provider_attempt(tmp_path, monkeypatch):
    """G9: with Docker absent each of the three paid attempts ended in 'not run', counted as the agent's to fix."""

    def no_docker(image):
        raise IsolationUnavailable("Docker could not run: no docker")

    monkeypatch.setattr(session, "preflight_isolation", no_docker)
    provider = _Counting()
    target = make_target(tmp_path)
    with pytest.raises(IsolationError, match="no attempt was started"):
        run_verified_task(
            target,
            tmp_path / "home",
            TaskSpec("x", checks=[ADD_CHECK], check_backend="docker"),
            provider,
            run_id="r1",
        )
    assert provider.calls == 0
    assert not (tmp_path / "home" / "runs" / "r1").exists()


def test_missing_wsl_check_boundary_stops_before_provider_attempt(tmp_path, monkeypatch):
    requested = []

    def no_wsl(image, *, backend, wsl_distro, source, checks):
        requested.append((image, backend, wsl_distro, source, checks))
        raise IsolationUnavailable("WSL bubblewrap is unavailable")

    monkeypatch.setattr(session, "preflight_isolation", no_wsl)
    provider = _Counting()
    target = make_target(tmp_path)
    with pytest.raises(IsolationError, match="no attempt was started"):
        run_verified_task(
            target,
            tmp_path / "home",
            TaskSpec("x", checks=[ADD_CHECK], check_backend="wsl"),
            provider,
            run_id="r1",
        )
    assert len(requested) == 1 and requested[0][1:3] == ("wsl", "Ubuntu")
    assert requested[0][3] != target and requested[0][3].name == "r1"
    assert len(requested[0][4]) == 1
    assert provider.calls == 0
    assert not (tmp_path / "home" / "runs" / "r1").exists()


@pytest.mark.parametrize("missing_stage", ["runtime", "collection", "selected"])
def test_missing_wsl_check_dependency_stops_before_provider_attempt(
    tmp_path, monkeypatch, missing_stage
):
    target = make_target(tmp_path)
    selected_check = ADD_CHECK
    if missing_stage == "selected":
        (target / "test_selected_dependency.py").write_text(
            "def test_selected_dependency():\n"
            "    import definitely_missing_studio_test_dependency\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "test_selected_dependency.py"], cwd=target, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-qm",
                "selected test",
            ],
            cwd=target,
            check=True,
        )
        selected_check = CheckSpec(
            "selected-dependency",
            tuple(pytest_argv("test_selected_dependency.py")),
            timeout_s=30,
        )
        (target / ".env").write_text("owner secret", encoding="utf-8")
    calls = []

    def check_runtime(source, argv, *, distro, timeout_s, max_output=4000, output_observer=None):
        calls.append((source, tuple(argv)))
        assert not (source / ".env").exists()
        stage = (
            "runtime"
            if "import pytest, hypothesis" in argv
            else "collection" if "--collect-only" in argv else "selected"
        )
        if stage == "selected" and missing_stage == "selected":
            content = (source / "test_selected_dependency.py").read_text(encoding="utf-8")
            assert "def test_selected_dependency():" in content
            assert "import definitely_missing_studio_test_dependency" in content
        failed = stage == missing_stage
        if failed and output_observer is not None and stage in {"collection", "selected"}:
            output_observer(
                "ModuleNotFoundError: No module named 'definitely_missing_studio_test_dependency'"
            )
        return SimpleNamespace(
            timed_out=False,
            exit_code=1 if failed else 0,
            output_tail=(
                "ModuleNotFoundError: No module named 'definitely_missing_studio_test_dependency'"
                if failed and stage in {"collection", "selected"}
                else "missing Linux test dependency" if failed else "ready"
            ),
        )

    monkeypatch.setattr(wsl_checks, "run_isolated_wsl", check_runtime)
    monkeypatch.setattr(session, "preflight_isolation", protected_checks.preflight_isolation)
    provider = _Counting()
    with pytest.raises(IsolationError, match="no attempt was started"):
        run_verified_task(
            target,
            tmp_path / "home",
            TaskSpec("x", checks=[selected_check], check_backend="wsl"),
            provider,
            run_id="r1",
        )
    assert provider.calls == 0
    assert not (tmp_path / "home" / "runs" / "r1").exists()
    assert not (tmp_path / "home" / "records" / "r1").exists()
    assert calls[0][1] == ("python", "-c", "import pytest, hypothesis")
    assert len(calls) == {"runtime": 1, "collection": 2, "selected": 3}[missing_stage]
    if missing_stage == "collection":
        assert calls[1][0] != target and calls[1][0].name == "r1"
        assert "--collect-only" in calls[1][1]
    if missing_stage == "selected":
        assert calls[2][1] == selected_check.argv


def test_selected_wsl_check_runtime_import_stops_before_provider_attempt(tmp_path, monkeypatch):
    target = make_target(tmp_path)
    (target / ".env").write_text("owner secret", encoding="utf-8")
    calls = []
    sources = []

    def check_runtime(source, argv, *, distro, timeout_s, max_output=4000, output_observer=None):
        sources.append(source)
        assert not (source / ".env").exists()
        calls.append(tuple(argv))
        selected_check = len(calls) == 3
        if selected_check and output_observer is not None:
            output_observer("ModuleNotFoundError: No module named 'missing_package'")
        return SimpleNamespace(
            timed_out=False,
            exit_code=1 if selected_check else 0,
            output_tail=(
                "ModuleNotFoundError: No module named 'missing_package'"
                if selected_check
                else "ready"
            ),
        )

    monkeypatch.setattr(wsl_checks, "run_isolated_wsl", check_runtime)
    monkeypatch.setattr(session, "preflight_isolation", protected_checks.preflight_isolation)
    provider = _Counting()
    with pytest.raises(IsolationError, match="no attempt was started"):
        run_verified_task(
            target,
            tmp_path / "home",
            TaskSpec("x", checks=[ADD_CHECK], check_backend="wsl"),
            provider,
            run_id="r1",
        )
    assert provider.calls == 0
    assert not (tmp_path / "home" / "runs" / "r1").exists()
    assert not (tmp_path / "home" / "records" / "r1").exists()
    assert len(calls) == 3 and calls[2] == tuple(ADD_CHECK.argv)
    assert all(source != target for source in sources)


def test_missing_dependency_before_long_output_stops_before_provider_attempt(tmp_path, monkeypatch):
    target = make_target(tmp_path)
    calls = []

    def check_runtime(source, argv, *, distro, timeout_s, max_output=4000, output_observer=None):
        stage = (
            "runtime"
            if "import pytest, hypothesis" in argv
            else "collection" if "--collect-only" in argv else "selected"
        )
        calls.append(stage)
        if stage == "selected":
            assert output_observer is not None
            output_observer("ModuleNotFoundError: No module na")
            output_observer("med 'definitely_missing_studio_test_dependency'\n" + "x" * 17000)
            return SimpleNamespace(timed_out=False, exit_code=1, output_tail="x" * 16000)
        return SimpleNamespace(timed_out=False, exit_code=0, output_tail="ready")

    monkeypatch.setattr(wsl_checks, "run_isolated_wsl", check_runtime)
    monkeypatch.setattr(session, "preflight_isolation", protected_checks.preflight_isolation)
    provider = _Counting()
    with pytest.raises(IsolationError, match="missing Linux dependency") as failure:
        run_verified_task(
            target,
            tmp_path / "home",
            TaskSpec("x", checks=[ADD_CHECK], check_backend="wsl"),
            provider,
            run_id="r1",
        )
    assert "definitely_missing_studio_test_dependency" not in str(failure.value)
    assert calls == ["runtime", "collection", "selected"] and provider.calls == 0
    assert not (tmp_path / "home" / "runs" / "r1").exists()
    assert not (tmp_path / "home" / "records" / "r1").exists()


def test_a_run_with_no_checks_and_no_contracts_asks_nothing_of_docker(tmp_path, monkeypatch):
    asked = []
    monkeypatch.setattr(session, "preflight_isolation", lambda image: asked.append(image))
    target = make_target(tmp_path)
    spec = TaskSpec("x", require_contracts=False, budget=TaskBudget(max_attempts=1))
    run_verified_task(target, tmp_path / "home", spec, _Counting(), run_id="r1")
    assert asked == []


def test_the_preflight_asks_docker_about_the_image_and_refuses_a_bad_name(monkeypatch):
    seen = []
    monkeypatch.setattr(protected_checks, "_ensure_image", lambda image: seen.append(image))
    preflight_isolation("local/check:1")
    assert seen == ["local/check:1"]
    for bad in ("", "-x", "has space"):
        with pytest.raises(IsolationUnavailable):
            preflight_isolation(bad)
    assert seen == ["local/check:1"]


# ---- G10: a run that changed nothing -------------------------------------------------------------------------------


class _DoesNothing(Scripted):
    def __init__(self):
        super().__init__()
        self.files = {}


def test_a_run_that_changes_no_file_is_unverified_and_cannot_be_promoted(tmp_path):
    """G10: it was a PASS, and --promote wrote an empty commit onto the target branch."""
    target = make_target(tmp_path)
    before = git(target, "rev-parse", "main")
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("do nothing", require_contracts=False, budget=TaskBudget(max_attempts=1)),
        _DoesNothing(),
        registry=Registry(tmp_path / "registry.db"),
        run_id="r1",
        promote_on_pass=True,
    )
    assert _gates(result)["change"] == "unverified"
    assert result.verdict.outcome == "UNVERIFIED", result.verdict.summary()
    assert git(target, "rev-parse", "main") == before and result.promoted_commit is None


def test_promote_refuses_a_tree_that_is_the_bases_whatever_the_verdict_says(tmp_path):
    target = make_target(tmp_path)
    workspace = create_run_workspace(target, tmp_path / "runs", "r1")
    cap = capture(workspace)
    before = git(target, "rev-parse", "main")
    with pytest.raises(PromotionRefused, match="changed nothing"):
        promote(workspace, cap, PromotionRequest("PASS", cap.tree_hash))
    assert git(target, "rev-parse", "main") == before


# ---- G11: links, and absolute paths ---------------------------------------------------------------------------------


def _symlink(path: Path, to: str) -> None:
    try:
        path.symlink_to(to)
    except (OSError, NotImplementedError):
        pytest.skip("this account cannot create a symbolic link here")


def test_links_in_finds_a_link_and_ignores_git(tmp_path):
    (tmp_path / "real.txt").write_text("x", encoding="utf-8")
    assert links_in(tmp_path) == []
    _symlink(tmp_path / "alias.txt", "real.txt")
    assert links_in(tmp_path) == ["alias.txt"]


def test_a_repository_that_holds_a_link_stops_the_run_before_the_provider_and_leaves_no_clone(
    tmp_path, monkeypatch
):
    """G11: every check refused the source, so each paid attempt ended in the same refusal."""
    # Git for Windows stores and checks out a link as a plain file unless core.symlinks is on, and with the
    # machine's config blanked it falls back to probing. Studio's own git calls drop every GIT_* variable except
    # the pointers to the global and system config files, so a config file is the only way to reach the clone it
    # makes. Point the global config at one that asks for links, so the clone holds one too wherever the account
    # can create links.
    links_on = tmp_path / "links-on.gitconfig"
    links_on.write_text("[core]\n\tsymlinks = true\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(links_on))
    target = make_target(tmp_path)
    _symlink(target / "README.link", "README.md")
    git(target, "add", "-A")
    git(target, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "link")
    stored = git(target, "ls-files", "-s", "README.link")
    assert stored.startswith("120000 "), f"git did not record README.link as a link: {stored!r}"
    provider = _Counting()
    with pytest.raises(IsolationError, match="holds links"):
        run_verified_task(
            target, tmp_path / "home", TaskSpec("x", checks=[ADD_CHECK]), provider, run_id="r1"
        )
    assert provider.calls == 0 and not (tmp_path / "home" / "runs" / "r1").exists()


@pytest.mark.parametrize("argv", [["/bin/sh", "-c", "x"], ["C:\\tools\\x.exe"], ["D:/tools/x.exe"]])
def test_an_absolute_host_program_is_refused_on_every_platform(argv):
    """G11: Path.is_absolute is per platform, so '/bin/sh' was accepted on Windows and refused on Linux."""
    with pytest.raises(IsolationUnavailable, match="host executable"):
        _container_argv(argv)


def test_host_interpreters_and_pytest_are_rewritten_for_the_container():
    assert _container_argv(["/usr/bin/python3", "-V"]) == ["python", "-V"]
    assert _container_argv(["pytest", "-q"]) == ["python", "-m", "pytest", "-q"]
    assert _container_argv(["echo", "hi"]) == ["echo", "hi"]


# ---- G12: an entry key the hash does not cover ---------------------------------------------------------------------


def test_an_entry_with_a_key_the_hash_does_not_cover_does_not_verify_even_against_the_anchor(
    tmp_path,
):
    """G12: 'auditor_comment' was shown in review output as if it were part of the record, and the chain verified."""
    path = tmp_path / "evidence.jsonl"
    store = EvidenceStore(path)
    store.append("request", {"prompt": "x"})
    head = store.append("note", {"n": 1})["hash"]
    lines = path.read_text(encoding="utf-8").splitlines()
    entry = json.loads(lines[0])
    entry["auditor_comment"] = "reviewed and approved"
    lines[0] = json.dumps(entry)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    report, _ = verify_chain(path, expected_head=head)
    assert not report.ok and any("not a readable entry" in p for p in report.problems)
    assert read_record(path, expected_head=head).status == "tampered"


# ---- G13: a record that verifies but is not shaped as Studio writes it ----------------------------------------------


def _shape(edit_kind, edit):
    def apply(entry):
        if entry["kind"] == edit_kind:
            edit(entry["payload"])

    return apply


MISSHAPED = {
    "check argv a number": _shape("check", lambda p: p.__setitem__("argv", 0)),
    "attempt a string": _shape("provider", lambda p: p.__setitem__("attempt", "x")),
    "files a string": _shape("claim", lambda p: p.__setitem__("files", "x")),
}


@pytest.mark.parametrize("name", sorted(MISSHAPED))
def test_a_misshaped_record_is_shown_as_unreadable_and_does_not_stop_the_listing(
    tmp_path, name, capsys
):
    """G13: 42 such shapes raised out of build_view, so one bad record broke 'list' for every run."""
    _, home, _ = run(tmp_path, registry=True)
    _rewrite(home, "r1", MISSHAPED[name])
    view = build_view(read_record(record_path(home, "r1")))
    assert view.run_status == "unreadable" and "not shaped as Studio writes them" in view.chain
    # The listing is not stopped (the row is printed) but the exit status says a record is bad (eighth review, F2).
    assert cmd.dispatch(parse("list", "--runs-home", str(home))) == 1
    assert "unreadable" in capsys.readouterr().out


def test_a_record_that_is_shaped_right_is_still_read_in_full(tmp_path):
    _, home, _ = run(tmp_path, registry=True)
    view = build_view(read_record(record_path(home, "r1")))
    assert view.run_status == "complete" and view.checks and view.sections["verdict"]


# ---- G14: what the docs and the view say about the sandbox, and the host's Hypothesis ------------------------------


def test_no_limit_or_guide_text_says_provider_written_checks_run_without_a_sandbox():
    """G14: the checks run in a container now; the review's own 'limits' still said isolation: none."""
    assert not any("without a sandbox" in limit or "isolation: none" in limit for limit in LIMITS)
    guide = (ROOT / "docs" / "verified-runs" / "user-guide.md").read_text(encoding="utf-8")
    assert "without a sandbox" not in guide


def _property_run(tmp_path, monkeypatch, *, isolated: bool, host_has_hypothesis: bool):
    contract = Contract(
        function="app.py::add",
        summary="add returns the arithmetic sum of its two arguments",
        behaviors=(Behavior("b1", "returns a plus b", ("test_app.py::test_add_sums",)),),
        properties=(
            Property(
                "p1",
                "addition does not depend on the order of its arguments",
                "equals",
                {"a": "integers()", "b": "integers()"},
                "b + a",
            ),
        ),
        plan=(PlanCheck("test_app.py::test_add_sums", ("b1", "p1"), "sums"),),
    )
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    ran = []

    def fake_run_check(*args, **kwargs):
        ran.append(kwargs.get("isolated"))
        return {"check_id": "p", "passed": True}

    monkeypatch.setattr(property_checks, "run_check", fake_run_check)
    monkeypatch.setattr(property_checks, "hypothesis_available", lambda: host_has_hypothesis)
    out = property_checks.run_properties(workspace, "t" * 40, contract, isolated=isolated)
    return out, ran


def test_a_property_run_in_the_container_does_not_ask_this_machine_for_hypothesis(
    tmp_path, monkeypatch
):
    """G14: where the host lacked Hypothesis every property became a gap, though the container has it."""
    out, ran = _property_run(tmp_path, monkeypatch, isolated=True, host_has_hypothesis=False)
    assert ran == [True] and out.gaps == [] and len(out.checks) == 1


def test_a_property_run_on_this_machine_still_needs_hypothesis_here(tmp_path, monkeypatch):
    out, ran = _property_run(tmp_path, monkeypatch, isolated=False, host_has_hypothesis=False)
    assert ran == [] and any("hypothesis is not installed here" in g.reason for g in out.gaps)


# ---- G15: the receipts key ------------------------------------------------------------------------------------------

RECEIPT = {
    "kind": "real_run",
    "work_order_id": "wo",
    "commit_sha": "a" * 40,
    "payload_sha256": "b" * 64,
}


@pytest.mark.parametrize("stuck", [b"", b"short"])
def test_an_empty_or_short_receipt_key_is_replaced_not_a_permanent_failure(tmp_path, stuck):
    """G15: an empty key file made issue() raise forever; approvals.py had been fixed and receipts.py had not."""
    home = tmp_path / "owner"
    home.mkdir()
    (home / "receipt-key-v1").write_bytes(stuck)
    receipts = ProtectedReceipts(home)
    issued = receipts.issue(**RECEIPT)
    assert receipts.verify(issued, **RECEIPT)
    assert len((home / "receipt-key-v1").read_bytes()) == 32


def test_issuers_racing_to_make_the_first_key_all_succeed_with_one_key(tmp_path):
    """G15: 4 of 200 trials of eight threads had an issuer read the key while its creator was still writing it."""
    for trial in range(25):
        home = tmp_path / f"owner{trial}"
        barrier = threading.Barrier(8)
        results: list[object] = []

        def issue():
            barrier.wait()
            try:
                results.append(ProtectedReceipts(home).issue(**RECEIPT))
            except Exception as exc:  # the failure under test
                results.append(exc)

        threads = [threading.Thread(target=issue) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert not [r for r in results if isinstance(r, Exception)], (trial, results)
        verifier = ProtectedReceipts(home)
        assert all(verifier.verify(r, **RECEIPT) for r in results)


def test_an_issuer_that_finds_the_key_still_being_written_waits_for_it_instead_of_replacing_it(
    tmp_path,
):
    """G15: with no wait, the second issuer gave up at once, replaced the key and minted receipts nobody else could verify."""
    home = tmp_path / "owner"
    home.mkdir()
    key_path = home / "receipt-key-v1"
    key_path.write_bytes(b"")  # the creator has made the file and not yet written it
    written = b"K" * 32

    def finish_writing():
        time.sleep(0.3)
        key_path.write_bytes(written)

    writer = threading.Thread(target=finish_writing)
    writer.start()
    try:
        issued = ProtectedReceipts(home).issue(**RECEIPT)
        assert (
            key_path.read_bytes() == written
        )  # read before the writer is joined: it was waited for, not replaced
    finally:
        writer.join(timeout=10)
    assert ProtectedReceipts(home).verify(issued, **RECEIPT)


# ---- G16: --branch must be a local branch --------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["v1", "origin/main", "HEAD", "refs/heads/main", "main~0", "nope"])
def test_a_target_that_is_not_a_local_branch_is_refused_before_a_clone_is_made(tmp_path, name):
    """G16: a tag or remote branch resolved to a commit, started a paid run, and failed only at promote."""
    target = make_target(tmp_path)
    git(target, "-c", "user.name=t", "-c", "user.email=t@t", "tag", "v1")
    with pytest.raises(IsolationError, match="not a local branch"):
        create_run_workspace(target, tmp_path / "runs", "r1", target_branch=name)
    assert not (tmp_path / "runs" / "r1").exists()


def test_a_local_branch_other_than_the_checked_out_one_is_accepted(tmp_path):
    target = make_target(tmp_path)
    git(target, "branch", "feature/x")
    workspace = create_run_workspace(target, tmp_path / "runs", "r1", target_branch="feature/x")
    assert workspace.target_branch == "feature/x"


# ---- G17: the Docker path had no unit coverage ------------------------------------------------------------------------


class _FakeDocker:
    """Stands in for the ``docker`` command and records every call. It proves what Studio ASKS Docker for, which the
    unit conftest's host-run double cannot; that Docker then does it is the install check's to show.
    """

    def __init__(self, inspected: dict | None = None):
        self.calls: list[list[str]] = []
        self.inspected = inspected if inspected is not None else self.secure_config()

    @staticmethod
    def secure_config() -> dict:
        return {
            "HostConfig": {
                "NetworkMode": "none",
                "ReadonlyRootfs": True,
                "Binds": None,
                "Mounts": [],
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges"],
            },
            "Config": {"User": "65534:65534"},
        }

    def docker(self, *args, timeout=30):
        self.calls.append(list(args))
        verb = args[0]
        if verb == "create":
            out = "a" * 12 if "--network" not in args else "b" * 12
        elif verb == "commit":
            out = "sha256:" + "c" * 64
        elif verb == "inspect" and "{{json .}}" in args:
            out = json.dumps(self.inspected)
        elif verb == "inspect":
            out = "0"
        else:
            out = ""
        return SimpleNamespace(stdout=out + "\n", stderr="", returncode=0)

    def install(self, monkeypatch):
        monkeypatch.setattr(protected_checks, "_docker", self.docker)
        monkeypatch.setattr(protected_checks, "_ensure_image", lambda image: None)
        monkeypatch.setattr(
            protected_checks.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0)
        )
        monkeypatch.setattr(
            protected_checks,
            "run_bounded",
            lambda *a, **k: SimpleNamespace(
                exit_code=0, timed_out=False, output_tail="ok", output_chars=2, duration_s=0.1
            ),
        )

    def creating(self) -> list[str]:
        return next(c for c in self.calls if c[0] == "create" and "--network" in c)


def _source(tmp_path: Path) -> Path:
    source = tmp_path / "src"
    source.mkdir()
    (source / "t.py").write_text("x = 1\n", encoding="utf-8")
    return source


def test_the_check_container_is_asked_for_no_network_a_read_only_root_no_mounts_and_a_non_root_user(
    tmp_path, monkeypatch
):
    """G17: run_isolated, _container_argv and the secure-inspect step had no unit test at all."""
    fake = _FakeDocker()
    fake.install(monkeypatch)
    result = run_isolated(_source(tmp_path), ["python", "t.py"], image="local/check:1")
    assert result.exit_code == 0 and result.isolation == "docker-no-mount"
    create = fake.creating()
    for flag, value in (("--network", "none"), ("--cap-drop", "ALL"), ("--user", "65534:65534")):
        assert create[create.index(flag) + 1] == value
    assert "--read-only" in create and "no-new-privileges" in create
    for call in fake.calls:  # nothing of the host is mounted into any container Studio makes
        assert not {"-v", "--volume", "--mount"} & set(call), call
    assert create[-2:] == ["python", "t.py"]


@pytest.mark.parametrize(
    "break_it",
    [
        lambda c: c["HostConfig"].update(NetworkMode="bridge"),
        lambda c: c["HostConfig"].update(ReadonlyRootfs=False),
        lambda c: c["HostConfig"].update(Binds=["C:/owner:/workspace:rw"]),
        lambda c: c["HostConfig"].update(Mounts=[{"Source": "/home"}]),
        lambda c: c["HostConfig"].update(CapDrop=[]),
        lambda c: c["HostConfig"].update(SecurityOpt=[]),
        lambda c: c["Config"].update(User=""),
    ],
    ids=["network", "read-only", "binds", "mounts", "caps", "no-new-privileges", "root"],
)
def test_a_container_that_does_not_have_the_asked_for_boundary_is_never_started(
    tmp_path, monkeypatch, break_it
):
    config = _FakeDocker.secure_config()
    break_it(config)
    fake = _FakeDocker(config)
    fake.install(monkeypatch)
    with pytest.raises(IsolationUnavailable, match="did not apply the required"):
        run_isolated(_source(tmp_path), ["python", "t.py"], image="local/check:1")
    assert not any(call[0] == "start" for call in fake.calls)


def test_a_source_with_a_link_is_refused_before_docker_is_asked_anything(tmp_path, monkeypatch):
    fake = _FakeDocker()
    fake.install(monkeypatch)
    source = _source(tmp_path)
    _symlink(source / "alias.py", "t.py")
    with pytest.raises(IsolationUnavailable, match="contains a link"):
        run_isolated(source, ["python", "t.py"], image="local/check:1")
    assert fake.calls == []


def test_the_status_page_checker_refuses_a_cited_test_that_asserts_nothing():
    """G17: the row for the Docker boundary cited an owner test that never touches Docker; a cited test must at least
    assert something."""
    from tests.unit.test_verified_run_status import problems

    page = "| Claim | Basis | Evidence or reason |\n|---|---|---|\n"
    me = "tests/unit/test_verified_run_seventh_review.py"
    assert (
        problems(
            page
            + f"| c | verified by test | {me}::test_pytest_9_subtests_are_counted_apart_from_tests_and_colour_codes_are_ignored |\n"
        )
        == []
    )
    assert problems(
        page + f"| c | verified by test | {me}::_nothing_asserted_here_for_the_checker |\n"
    )


def _nothing_asserted_here_for_the_checker():
    return 1


# ---- G18: a partly reported token count is not the total ---------------------------------------------------------------


def test_tokens_with_output_unreported_are_unknown_not_the_input_alone():
    """G18: input_tokens=60 and no output was read as 'measured 60' against a cap of 100."""
    partial = entry_from_usage("t", 1, Usage(input_tokens=60), model="m")
    assert partial.measured_tokens is None
    whole = entry_from_usage(
        "t", 1, Usage(input_tokens=60, output_tokens=60, cache_read_tokens=5), model="m"
    )
    assert whole.measured_tokens == 125
    assert entry_from_usage("t", 1, Usage(output_tokens=60), model="m").measured_tokens is None


def test_a_token_cap_with_a_partly_reported_attempt_stops_the_task_as_not_enforceable():
    entry = entry_from_usage("t", 1, Usage(input_tokens=60), model="m")
    reason = _over(TaskBudget(max_tokens=100), totals([entry]))
    assert reason is not None and "cannot be enforced" in reason
    both = entry_from_usage("t", 1, Usage(input_tokens=60, output_tokens=60), model="m")
    assert "120 tokens used" in _over(TaskBudget(max_tokens=100), totals([both]))


# ---- G19: a registry connection that is never closed ----------------------------------------------------------------------


def test_every_registry_connection_is_closed(tmp_path, monkeypatch):
    """G19: ``with sqlite3.connect()`` commits and does not close, so every call left an open connection."""
    opened: list[sqlite3.Connection] = []

    class Tracking(sqlite3.Connection):
        closed = False

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            opened.append(self)

        def close(self):
            self.closed = True
            super().close()

    real = sqlite3.connect
    monkeypatch.setattr(
        duplicates.sqlite3, "connect", lambda *a, **k: real(*a, factory=Tracking, **k)
    )
    repo = make_target(tmp_path, {"a.py": "def f():\n    return 1\n"})
    registry = Registry(tmp_path / "registry.db")
    registry.refresh(repo, "HEAD")
    registry.indexed_commit()
    functions = extract_functions("def g(a):\n    return a\n", "g.py")
    registry.candidates(next(iter(functions.values())))
    assert opened and all(connection.closed for connection in opened)
