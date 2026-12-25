"""Regression tests for the defects the sixth independent review reproduced (work orders ee9f8328, 77a27fa9, cf5bd412,
0db2a9e5, e35ea1de).

Each test states the defect it closes. They are kept apart from the module tests so the review's findings can be read
as a set. F-numbers are the review's own.
"""

from __future__ import annotations

import ast
import copy
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from core.verified_runs.approvals import OwnerApproval, OwnerApprovals, _subject_hash
from core.verified_runs.check_runner import pytest_argv, run_check, runs_pytest
from core.verified_runs.contract import Property, PropertyRejected, generate_property_test
from core.verified_runs.duplicates import MIN_REASON_WORDS, Registry, _valid_reason
from core.verified_runs.evidence import (
    GENESIS,
    EvidenceStore,
    EvidenceTampered,
    _canonical,
    _entry_hash,
    read_record,
)
from core.verified_runs.isolation import (
    IsolationError,
    PromotionRefused,
    PromotionRequest,
    capture,
    create_run_workspace,
    promote,
)
from core.verified_runs.marker import read_marker
from core.verified_runs.mutation import generate_mutants
from core.verified_runs.owner import (
    OwnerActionRefused,
    approve_exception,
    pending_exceptions,
    promote_recorded,
    record_path,
    why_nothing_to_waive,
)
from core.verified_runs.providers.base import PROVIDER_ENV, Usage
from core.verified_runs.providers.claude_code import ClaudeCodeAdapter as RealAdapter
from core.verified_runs.pyfunctions import (
    analyze_capture,
    diff_functions,
    extract_functions,
    split_occurrence,
)
from core.verified_runs.session import CheckSpec, TaskSpec, run_verified_task
from core.verified_runs.task_loop import TaskBudget, _over
from core.verified_runs.spend import SpendEntry, totals
from interfaces.cli.commands import verified_run as cmd
from tests.unit.test_verified_run_cli import (
    parse,
    use_scenario,
)  # noqa: F401  (target is a fixture)
from tests.unit.test_verified_run_fourth_review import (
    ADD_CHECK,
    Scripted,
    git,
    make_target,
    run,
)

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def target(tmp_path):
    return make_target(tmp_path)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.delenv(PROVIDER_ENV, raising=False)


# ---- F1: same-named definitions hid each other --------------------------------------------------------------------

ACCOUNT = (
    "class Account:\n"
    "    @property\n"
    "    def balance(self):\n"
    "        return self._cents / 100\n\n"
    "    @balance.setter\n"
    "    def balance(self, value):\n"
    "        self._cents = int(value * 100)\n"
)


def test_every_definition_of_a_repeated_name_is_found_the_first_plain_and_the_rest_numbered():
    """F1: a later definition overwrote an earlier one, so the getter of a property was never looked at."""
    found = extract_functions(ACCOUNT, "app.py")
    assert sorted(found) == ["Account.balance", "Account.balance#2"]
    assert found["Account.balance"].lineno < found["Account.balance#2"].lineno


@pytest.mark.parametrize(
    "source",
    [
        "if X:\n    def calc(a):\n        return a\nelse:\n    def calc(a):\n        return -a\n",
        "try:\n    def calc(a):\n        return a\nexcept E:\n    def calc(a):\n        return -a\n",
        "from functools import singledispatch\n\n\n@singledispatch\ndef f(x):\n    return 0\n\n\n"
        "@f.register(int)\ndef _(x):\n    return 1\n\n\n@f.register(str)\ndef _(x):\n    return 2\n",
    ],
)
def test_the_number_of_functions_found_is_the_number_defined(source):
    """F1, the guard: any count short of the definitions in the source means one of them is not analysed."""
    defined = sum(isinstance(n, ast.FunctionDef) for n in ast.walk(ast.parse(source)))
    assert len(extract_functions(source, "app.py")) == defined


def _diff(before: str, after: str):
    return diff_functions(
        {"app.py": extract_functions(before, "app.py")},
        {"app.py": extract_functions(after, "app.py")},
    )


def test_a_rewritten_property_getter_is_a_changed_function():
    """F1: the diff compared setter with setter and saw nothing."""
    changed = _diff(ACCOUNT, ACCOUNT.replace("/ 100", "/ 10"))
    assert [c.after.qualname for c in changed.changed] == ["Account.balance"]


def test_a_deleted_property_getter_is_a_removed_function():
    getterless = ACCOUNT.replace(
        "    @property\n    def balance(self):\n        return self._cents / 100\n\n", ""
    )
    diff = _diff(ACCOUNT, getterless)
    # The setter is now the only definition, so it takes the plain name; the second one is gone.
    assert [r.qualname for r in diff.removed] == ["Account.balance#2"]
    assert [c.after.qualname for c in diff.changed] == ["Account.balance"]


def test_a_changed_first_branch_of_two_same_named_definitions_is_reported():
    before = "if X:\n    def calc(a):\n        return a + 1\nelse:\n    def calc(a):\n        return a - 1\n"
    changed = _diff(before, before.replace("a + 1", "a * 9"))
    assert [c.after.qualname for c in changed.changed] == ["calc"]


def test_a_name_bound_to_a_lambda_is_a_function():
    """F1: logic written as ``f = lambda ...`` was invisible to the contract, duplicate and mutation checks."""
    found = extract_functions("double = lambda x: x * 2\n", "app.py")
    assert list(found) == ["double"] and found["double"].params == ("x",)
    changed = _diff("double = lambda x: x * 2\n", "double = lambda x: x * 3\n")
    assert [c.after.qualname for c in changed.changed] == ["double"]


@pytest.mark.parametrize(
    "name,expected", [("a.b", ("a.b", 1)), ("a.b#2", ("a.b", 2)), ("a#x", ("a#x", 1))]
)
def test_split_occurrence(name, expected):
    assert split_occurrence(name) == expected


def test_mutants_of_the_second_definition_come_from_the_second_definition():
    """F1: the mutation gate looked a function up by its name, so it could never reach the second of two."""
    source = "def f(a):\n    return a + 1\n\n\ndef f(a):\n    return a - 7\n"
    second = generate_mutants(source, "f#2")
    assert second and all(
        "a + 1" in m.source for m in second
    )  # the first definition is untouched in every mutant
    assert any("a - 8" in m.source or "a + 7" in m.source for m in second)
    assert generate_mutants(source, "f#3") == []


def test_a_property_about_a_repeated_name_is_rejected():
    source = "def f(a):\n    return a + 1\n\n\ndef f(a):\n    return a - 7\n"
    info = extract_functions(source, "mod.py")["f#2"]
    with pytest.raises(PropertyRejected, match="more than once"):
        generate_property_test(
            Property("p", "adds", "equals", {"a": "integers()"}, "a - 7"), info, source
        )


def _end_to_end(tmp_path, before: str, after: str, test: str):
    target = make_target(tmp_path, {"README.md": "x\n", "app.py": before})
    check = CheckSpec("t", tuple(pytest_argv("test_app.py")), (), "it")
    provider = Scripted(after)
    provider.files = {"app.py": after, "test_app.py": test}
    return run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec(
            "change", checks=[check], budget=TaskBudget(max_attempts=1), require_contracts=True
        ),
        provider,
        registry=Registry(tmp_path / "reg.db"),
        run_id="r1",
        owner=OwnerApprovals(tmp_path / "home"),
    )


def test_a_rewritten_property_getter_does_not_pass_without_a_contract(tmp_path):
    """F1, end to end: the verdict was PASS with no contract for the function the provider rewrote."""
    after = ACCOUNT.replace("/ 100", "/ 10")
    test = "from app import Account\n\n\ndef test_it():\n    a = Account()\n    a._cents = 250\n    assert a.balance == 25.0\n"
    result = _end_to_end(tmp_path, ACCOUNT, after, test)
    assert result.verdict.outcome != "PASS"
    contracts = next(g for g in result.verdict.gates if g.name == "contracts")
    assert contracts.state != "pass" and "balance" in contracts.detail


# ---- F2: a refused promotion destroyed edits git does not report --------------------------------------------------


@pytest.mark.parametrize("run_touches_the_file", [True, False], ids=["same-file", "other-file"])
def test_promotion_is_refused_when_the_checkout_has_a_file_marked_assume_unchanged(
    tmp_path, run_touches_the_file
):
    """F2: `status` does not list the edit, and the cleanup after a failed merge (`reset --hard`) overwrote it."""
    target = make_target(tmp_path, {"README.md": "x\n", "cfg.txt": "orig\n", "other.txt": "o\n"})
    ws = create_run_workspace(target, tmp_path / "runs", "r1")
    git(target, "update-index", "--assume-unchanged", "cfg.txt")
    (target / "cfg.txt").write_text("MY LOCAL EDIT\n", encoding="utf-8")
    changed = "cfg.txt" if run_touches_the_file else "other.txt"
    (ws.path / changed).write_text("provider change\n", encoding="utf-8")
    cap = capture(ws)
    before = git(target, "rev-parse", "main")
    with pytest.raises(PromotionRefused, match="assume-unchanged"):
        promote(ws, cap, PromotionRequest("PASS", cap.tree_hash))
    assert (target / "cfg.txt").read_text(encoding="utf-8") == "MY LOCAL EDIT\n"
    assert git(target, "rev-parse", "main") == before


def test_a_skip_worktree_edit_survives_a_promotion_that_cannot_go_ahead(tmp_path):
    """F2, what held: git itself refuses to overwrite a skip-worktree edit and `reset --hard` leaves it alone."""
    target = make_target(tmp_path, {"README.md": "x\n", "cfg.txt": "orig\n"})
    ws = create_run_workspace(target, tmp_path / "runs", "r1")
    git(target, "update-index", "--skip-worktree", "cfg.txt")
    (target / "cfg.txt").write_text("MY LOCAL EDIT\n", encoding="utf-8")
    (ws.path / "cfg.txt").write_text("provider change\n", encoding="utf-8")
    cap = capture(ws)
    with pytest.raises(PromotionRefused):
        promote(ws, cap, PromotionRequest("PASS", cap.tree_hash))
    assert (target / "cfg.txt").read_text(encoding="utf-8") == "MY LOCAL EDIT\n"


# ---- F3: the duplicate registry skipped files with a non-ASCII name -------------------------------------------------


def test_the_registry_indexes_a_python_file_whose_name_is_not_ascii(tmp_path):
    """F3: git quotes such a name unless told not to, and a quoted name never ends in .py."""
    body = (
        "def process(items):\n"
        + "".join(f"    v{i} = items[{i}] * {i}\n" for i in range(40))
        + "    return v0\n"
    )
    repo = make_target(
        tmp_path, {"caf\u00e9.py": body, "plain.py": body.replace("process", "other")}
    )
    report = Registry(tmp_path / "reg.db").refresh(repo, "HEAD")
    assert report.files == 2 and report.functions == 2


# ---- F4: input that crashed a reader or the run ----------------------------------------------------------------------


def _scenario_run(tmp_path, target, monkeypatch, steps, *flags):
    use_scenario(monkeypatch, tmp_path, steps)
    home = tmp_path / "h"
    code = cmd.dispatch(
        parse(
            "start",
            "--repo",
            str(target),
            "--request",
            "r",
            "--runs-home",
            str(home),
            "--no-contracts",
            "--no-duplicate-check",
            "--max-attempts",
            "1",
            *flags,
        )
    )
    return code, home


def _text(text: str) -> dict:
    return {
        "emit": {
            "type": "assistant",
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
        }
    }


@pytest.mark.parametrize(
    "name,steps",
    [
        ("lone surrogate", [_text("done"), {"result": {"result": "done \ud800 ok"}}]),
        ("huge cost", [_text("done"), {"result": {"total_cost_usd": 10**400}}]),
        (
            "4300 digit integer",
            [
                _text("done"),
                {"raw": '{"type":"result","subtype":"success","num_turns":' + "9" * 5000 + "}"},
                {"result": {}},
            ],
        ),
        (
            "message that is a string",
            [{"emit": {"type": "assistant", "message": "hello"}}, _text("done"), {"result": {}}],
        ),
        (
            "message that is a string, user",
            [{"emit": {"type": "user", "message": "hello"}}, _text("done"), {"result": {}}],
        ),
        ("line nested too deep", [{"raw": "[" * 100000}, _text("done"), {"result": {}}]),
    ],
)
def test_a_stream_line_the_provider_can_write_is_recorded_not_a_crash(
    tmp_path, target, monkeypatch, capsys, name, steps
):
    """F4: each of these raised out of the run, after the attempt was paid for, with no run id or record printed."""
    code, home = _scenario_run(tmp_path, target, monkeypatch, steps)
    out = capsys.readouterr().out
    assert code in (0, 1), name
    assert "run: " in out and "record: " in out, name


def _bad_record(tmp_path, line: bytes) -> Path:
    path = tmp_path / "evidence.jsonl"
    EvidenceStore(path).append("request", {"prompt": "x"})
    with open(path, "ab") as handle:
        handle.write(line + b"\n")
    return path


def test_a_record_line_nested_past_the_parser_is_a_tampered_record_not_a_crash(tmp_path):
    deep = (
        b'{"seq":2,"kind":"note","payload":'
        + b"[" * 200000
        + b"]" * 200000
        + b',"prev":"a","hash":"b"}'
    )
    assert read_record(_bad_record(tmp_path, deep)).status == "tampered"


def test_listing_survives_one_record_nested_past_the_parser(tmp_path, capsys):
    home = tmp_path / "h"
    EvidenceStore(home / "records" / "good" / "evidence.jsonl").append("request", {"prompt": "x"})
    bad = home / "records" / "zbad" / "evidence.jsonl"
    EvidenceStore(bad).append("request", {"prompt": "x"})
    with open(bad, "ab") as handle:
        handle.write(
            b'{"seq":2,"kind":"note","payload":'
            + b"[" * 200000
            + b"]" * 200000
            + b',"prev":"a","hash":"b"}\n'
        )
    cmd.dispatch(parse("list", "--runs-home", str(home)))
    out = capsys.readouterr().out
    assert "good" in out and "zbad" in out


def test_a_record_entry_holding_text_that_cannot_be_encoded_is_a_tampered_record(tmp_path):
    """F4: the hash of an entry with a lone surrogate raised from inside the reader."""
    entry = {"seq": 2, "kind": "note", "payload": {"t": "\ud800"}, "prev": "a", "hash": "b"}
    path = tmp_path / "evidence.jsonl"
    EvidenceStore(path).append("request", {"prompt": "x"})
    with open(path, "ab") as handle:
        handle.write(json.dumps(entry).encode("ascii") + b"\n")
    assert read_record(path).status == "tampered"


def test_text_a_provider_wrote_that_utf8_cannot_encode_is_recorded_as_a_question_mark(tmp_path):
    store = EvidenceStore(tmp_path / "evidence.jsonl")
    entry = store.append("request", {"prompt": "a\ud800b"})
    assert entry["payload"]["prompt"] == "a?b"
    assert read_record(tmp_path / "evidence.jsonl").status != "tampered"


def test_a_contracts_file_nested_past_the_parser_is_a_gap_not_a_crash(tmp_path):
    """F4: the provider writes this file itself; RecursionError escaped a handler that caught only ValueError."""
    provider = Scripted()
    provider.files["studio-contracts.json"] = "[" * 100000 + "]" * 100000
    result = run_verified_task(
        make_target(tmp_path),
        tmp_path / "home",
        TaskSpec(
            "do", checks=[ADD_CHECK], budget=TaskBudget(max_attempts=1), require_contracts=True
        ),
        provider,
        run_id="r1",
    )
    assert result.verdict is not None and result.verdict.outcome != "PASS"


@pytest.mark.parametrize("shape", ["chain", "brackets"])
def test_provider_python_the_parser_cannot_take_in_is_unverified_not_a_crash(tmp_path, shape):
    """F4: a 200,000 term sum, written by the provider, raised RecursionError out of the change analysis."""
    junk = (
        "X = " + ("+".join(["1"] * 200000) if shape == "chain" else "[" * 5000 + "]" * 5000) + "\n"
    )
    provider = Scripted(junk + "\ndef add(a, b):\n    return a + b\n")
    result = run_verified_task(
        make_target(tmp_path),
        tmp_path / "home",
        TaskSpec(
            "do", checks=[ADD_CHECK], budget=TaskBudget(max_attempts=1), require_contracts=False
        ),
        provider,
        run_id="r1",
    )
    assert result.verdict.outcome != "PASS"
    assert any(g.name == "change_analysis" and g.state != "pass" for g in result.verdict.gates)


def test_a_file_the_parser_cannot_take_in_is_a_parse_failure(tmp_path):
    target = make_target(tmp_path)
    ws = create_run_workspace(target, tmp_path / "runs", "r1")
    (ws.path / "big.py").write_text("X = " + "+".join(["1"] * 200000) + "\n", encoding="utf-8")
    changes = analyze_capture(ws, capture(ws))
    assert changes.unparsable == ["big.py"] and not changes.verified


def _passing_run(tmp_path, run_id="rr"):
    result = run(tmp_path, registry=True)[2]
    assert result.verdict.outcome == "PASS", result.verdict.summary()
    return tmp_path / "home", result


def _rewrite(home: Path, run_id: str, edit) -> None:
    path = record_path(home, run_id)
    entries = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    prev, out = GENESIS, []
    for entry in entries:
        entry = copy.deepcopy(entry)
        edit(entry)
        entry["prev"] = prev
        entry["hash"] = _entry_hash(entry["seq"], entry["kind"], entry["payload"], prev)
        prev = entry["hash"]
        out.append(_canonical(entry))
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def _edit_capture(key, value, delete=False):
    def edit(entry):
        if entry["kind"] == "capture":
            if delete:
                entry["payload"].pop(key, None)
            else:
                entry["payload"][key] = value

    return edit


REWRITES = {
    "commit deleted": _edit_capture("commit", None, True),
    "commit an int": _edit_capture("commit", 5),
    "changed_files a list of strings": _edit_capture("changed_files", ["a.py"]),
    "changed_files an int": _edit_capture("changed_files", 3),
    "ignored_paths an int": _edit_capture("ignored_paths", 7),
    "base_commit deleted": _edit_capture("base_commit", None, True),
    "tree_hash a list": _edit_capture("tree_hash", ["x"]),
}


@pytest.mark.parametrize("name", sorted(REWRITES))
def test_a_record_rewritten_with_recomputed_hashes_is_refused_by_promote_not_a_traceback(
    tmp_path, name
):
    """F4: a capture with no commit raised KeyError out of the marker read, outside the guarded region."""
    home, _ = _passing_run(tmp_path)
    _rewrite(home, "r1", REWRITES[name])
    with pytest.raises((OwnerActionRefused, EvidenceTampered)):
        promote_recorded(home, "r1", confirmed=True)


@pytest.mark.parametrize("name", sorted(REWRITES))
def test_a_rewritten_record_is_shown_and_listed_and_its_pending_listing_given_without_a_traceback(
    tmp_path, name, capsys
):
    """F4: a changed_files that was a list of strings or a number raised TypeError out of show and list."""
    home, _ = _passing_run(tmp_path)
    _rewrite(home, "r1", REWRITES[name])
    capsys.readouterr()
    cmd.dispatch(parse("show", "r1", "--runs-home", str(home)))
    shown = capsys.readouterr().out
    cmd.dispatch(parse("list", "--runs-home", str(home)))
    listed = capsys.readouterr().out
    assert shown.startswith("RUN ") and "record:" in shown  # a rendered run, not a traceback
    assert "r1" in listed
    try:
        pending_exceptions(home, "r1")
        why_nothing_to_waive(home, "r1")
    except (OwnerActionRefused, EvidenceTampered):
        pass


def test_an_approval_whose_mac_is_not_ascii_is_not_valid_and_does_not_raise(tmp_path):
    owner = OwnerApprovals(tmp_path)
    good = owner.approve({"a": 1})
    assert (
        owner.verify(OwnerApproval(good.subject_hash, good.issued_at, "\u00e9"), {"a": 1}) is False
    )
    assert owner.verify(OwnerApproval(good.subject_hash, good.issued_at, 7), {"a": 1}) is False  # type: ignore[arg-type]
    assert owner.verify(good, {"a": 1}) is True


def test_a_key_file_too_short_to_be_a_key_is_replaced_and_never_trusted(tmp_path):
    """F4, suspected by the review: an empty key file made every approval computable by anyone."""
    owner = OwnerApprovals(tmp_path)
    owner.key_path.write_bytes(b"")
    digest = _subject_hash({"a": 1})
    forged = OwnerApproval(digest, "t", OwnerApprovals._mac(b"", digest, "t"))
    assert owner.verify(forged, {"a": 1}) is False
    assert owner._key(create=False) is None
    key = owner._key(create=True)
    assert key is not None and len(key) >= 16 and owner.key_path.read_bytes() == key
    assert owner.verify(forged, {"a": 1}) is False


@pytest.mark.skipif(os.name == "nt", reason="owner-only file modes are POSIX")
def test_a_new_key_file_is_owner_only_from_the_moment_it_exists(tmp_path):
    owner = OwnerApprovals(tmp_path)
    owner._key(create=True)
    assert owner.key_path.stat().st_mode & 0o077 == 0


# ---- F5: usage figures defeated the caps -----------------------------------------------------------------------------


@pytest.mark.parametrize("cost", [math.nan, math.inf, -math.inf, -5.0, 10**400, True, "9", None])
def test_a_cost_that_is_not_a_quantity_spent_is_not_reported(cost):
    assert Usage(reported_cost_usd=cost).reported_cost_usd is None  # type: ignore[arg-type]


@pytest.mark.parametrize("tokens", [-10_000_000, True, 1.5, "7"])
def test_a_token_count_that_is_not_a_quantity_is_not_reported(tokens):
    usage = Usage(input_tokens=tokens, output_tokens=tokens)  # type: ignore[arg-type]
    assert usage.input_tokens is None and usage.output_tokens is None


def test_ordinary_figures_are_kept():
    usage = Usage(input_tokens=0, output_tokens=12, reported_cost_usd=0.0021)
    assert (usage.input_tokens, usage.output_tokens, usage.reported_cost_usd) == (0, 12, 0.0021)


def test_a_figure_that_is_not_reported_stops_a_task_with_a_cap_on_it():
    entry = SpendEntry("t", 1, "m", None, None, None, None, None, None)
    assert "cannot be enforced" in (
        _over(TaskBudget(max_estimated_usd=0.001), totals([entry])) or ""
    )


@pytest.mark.parametrize("cost", [math.nan, -5.0])
def test_a_cap_holds_when_the_provider_reports_a_cost_that_is_not_a_quantity(
    tmp_path, target, monkeypatch, capsys, cost
):
    """F5: with NaN or a negative cost the spend never reached the cap, so all four attempts ran."""
    steps = [_text("done"), {"result": {"total_cost_usd": cost}}]
    use_scenario(monkeypatch, tmp_path, steps)
    cmd.dispatch(
        parse(
            "start",
            "--repo",
            str(target),
            "--request",
            "r",
            "--runs-home",
            str(tmp_path / "h"),
            "--no-contracts",
            "--no-duplicate-check",
            "--max-attempts",
            "4",
            "--max-usd",
            "0.001",
            "--check",
            'never=python -c "raise SystemExit(1)"',
        )
    )
    attempts = [
        line for line in capsys.readouterr().out.splitlines() if line.strip().startswith("attempt ")
    ]
    assert len(attempts) == 1


@pytest.mark.parametrize(
    "flag,value",
    [
        ("--max-usd", "nan"),
        ("--max-usd", "inf"),
        ("--max-usd", "-1"),
        ("--max-usd", "0"),
        ("--max-tokens", "0"),
        ("--max-attempts", "-2"),
        ("--max-wall", "nan"),
        ("--attempt-timeout", "0"),
    ],
)
def test_a_cap_that_could_never_stop_the_task_is_a_usage_error(flag, value, capsys):
    with pytest.raises(SystemExit) as raised:
        parse("start", "--repo", "x", "--request", "r", flag, value)
    assert raised.value.code == 2


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_estimated_usd", math.nan),
        ("max_estimated_usd", -1.0),
        ("max_tokens", 0),
        ("max_wall_s", math.inf),
    ],
)
def test_a_budget_a_library_caller_builds_with_a_cap_that_never_stops_is_refused(field, value):
    with pytest.raises(ValueError):
        TaskBudget(**{field: value})


# ---- F6: the property oracle could reach the function under test ------------------------------------------------------

SLUG = "def slugify(s):\n    return s.lower().replace(' ', '-')\n"


@pytest.mark.parametrize(
    "expect",
    [
        '(c for c in ()).gi_frame.f_globals["slugify"](s)',
        '(c for c in ()).gi_frame.f_builtins["__import__"]("os").getcwd() != ""',
        "s.__class__",
        "s.format",
        "len.__call__(s)",
    ],
)
def test_an_expectation_that_reaches_a_frame_a_global_or_a_builtin_is_rejected(expect):
    info = extract_functions(SLUG, "mod.py")["slugify"]
    prop = Property("p1", "slugify is lowercase and dashed", "holds", {"s": "text()"}, expect)
    with pytest.raises(PropertyRejected):
        generate_property_test(prop, info, SLUG)


def test_an_expectation_made_of_methods_of_plain_values_is_still_accepted():
    info = extract_functions(SLUG, "mod.py")["slugify"]
    prop = Property(
        "p1",
        "no uppercase remains",
        "holds",
        {"s": "text()"},
        "result == result.lower() and ' ' not in result",
    )
    assert "def test_property_p1" in generate_property_test(prop, info, SLUG)


# ---- F7: a placeholder was accepted as a justification ------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "aaaaaaaaaaaaaaaaaaaaaaaa",
        "TBD TBD TBD TBD TBD TBD",
        "n/a n/a n/a n/a n/a n/a",
        "todo todo todo todo todo todo",
        "xxxx yyyy xxxx yyyy xxxx",
        "short",
        12,
        None,
    ],
)
def test_a_placeholder_is_not_a_reason(text):
    assert _valid_reason(text) is False


def test_a_sentence_that_says_something_is_a_reason():
    assert _valid_reason("this one parses bytes from the wire, the other parses text from a file")
    assert MIN_REASON_WORDS >= 3


# ---- F8: a command that mentioned pytest failed permanently -------------------------------------------------------------


@pytest.mark.parametrize(
    "argv,expected",
    [
        (["python", "-m", "pytest", "tests"], True),
        (["pytest", "-q"], True),
        (["/usr/bin/pytest"], True),
        ("C:\\Python\\Scripts\\pytest.exe -q".split(), True),
        (["py.test"], True),
        (["python", "-c", "print('lint clean')  # not a pytest run"], False),
        (["python", "check_pytest_config.py"], False),
        (["make", "lint"], False),
    ],
)
def test_a_command_is_pytest_when_it_is_not_merely_a_command_that_mentions_it(argv, expected):
    assert runs_pytest(argv) is expected


def test_a_passing_command_that_only_mentions_pytest_passes(tmp_path):
    target = make_target(tmp_path)
    ws = create_run_workspace(target, tmp_path / "runs", "r1")
    cap = capture(ws)
    result = run_check(
        ws.path,
        [sys.executable, "-c", "print('lint clean')  # not a pytest run"],
        "lint",
        cap.tree_hash,
    )
    assert result["passed"] is True


# ---- F9: a mistyped run id created files; start mishandled a folder that is not a repository -------------------------------


@pytest.mark.parametrize("run_id", ["", ".", ".."])
def test_an_approve_for_a_run_id_that_names_no_run_creates_nothing(tmp_path, run_id):
    home = tmp_path / "home"
    (home / "records").mkdir(parents=True)
    before = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    with pytest.raises((OwnerActionRefused, EvidenceTampered, OSError)):
        approve_exception(home, run_id, "duplicates", confirmed=True)
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == before


def test_start_in_a_folder_that_is_not_a_repository_says_so_and_does_not_traceback(
    tmp_path, capsys
):
    plain = tmp_path / "plain"
    plain.mkdir()
    code = cmd.dispatch(
        parse(
            "start",
            "--repo",
            str(plain),
            "--request",
            "r",
            "--runs-home",
            str(tmp_path / "h"),
            "--no-contracts",
            "--no-duplicate-check",
        )
    )
    err = capsys.readouterr().err
    assert code != 0 and "not a git working tree" in err and "detached" not in err


def test_the_isolation_names_a_folder_that_is_not_there_and_one_that_is_not_a_repository(tmp_path):
    with pytest.raises(IsolationError, match="not a folder"):
        create_run_workspace(tmp_path / "missing", tmp_path / "runs", "r1")
    (tmp_path / "plain").mkdir()
    with pytest.raises(IsolationError, match="not a git working tree"):
        create_run_workspace(tmp_path / "plain", tmp_path / "runs", "r1")


# ---- F10: the approvals lock reported a permission problem as a held lock --------------------------------------------------


@pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions a non-root account is bound by",
)
def test_an_approvals_folder_this_account_cannot_write_is_reported_as_that_and_at_once(tmp_path):
    home = run(tmp_path)[1]  # no duplicate registry: an open gate for `approve` to act on
    folder = home / "approvals"
    folder.mkdir(exist_ok=True)
    folder.chmod(0o555)
    try:
        started = time.monotonic()
        with pytest.raises(OwnerActionRefused) as raised:
            approve_exception(home, "r1", "duplicates", confirmed=True)
        assert "another approval" not in str(raised.value) and "may not write" in str(raised.value)
        assert time.monotonic() - started < 5
    finally:
        folder.chmod(0o755)


# ---- F11: a linked worktree on a run branch with no marker read as not managed ----------------------------------------------


def test_a_linked_worktree_on_a_studio_run_branch_with_no_marker_is_unreadable_not_unmanaged(
    tmp_path,
):
    target = make_target(tmp_path)
    worktree = tmp_path / "wt"
    git(target, "worktree", "add", "-q", "-b", "studio/run/abc123", str(worktree))
    assert read_marker(worktree).status == "unreadable"


def test_a_linked_worktree_on_another_branch_is_not_managed(tmp_path):
    target = make_target(tmp_path)
    worktree = tmp_path / "wt"
    git(target, "worktree", "add", "-q", "-b", "feature/x", str(worktree))
    assert read_marker(worktree).status == "not_managed"


# ---- F12: the migration notes claimed a check of the skill set that does not exist -------------------------------------------


def test_the_init_report_records_what_else_the_cli_loaded_and_does_not_refuse_it(
    tmp_path, target, monkeypatch, capsys
):
    """F12: the docs said the report was checked for an empty skill set; it is recorded, which the docs now say."""
    scenario = tmp_path / "scenario.json"
    scenario.write_text(
        json.dumps(
            {
                "init": {"skills": ["evil-skill"], "plugins": [{"name": "p"}], "agents": ["a1"]},
                "steps": [_text("done"), {"result": {}}],
            }
        ),
        encoding="utf-8",
    )
    from core.verified_runs.providers import claude_code

    fake = ROOT / "tests" / "fixtures" / "verified_runs" / "fake_claude.py"
    monkeypatch.setattr(
        claude_code, "ClaudeCodeAdapter", lambda **_kwargs: _adapter(fake, scenario)
    )
    code = cmd.dispatch(
        parse(
            "start",
            "--repo",
            str(target),
            "--request",
            "r",
            "--runs-home",
            str(tmp_path / "h"),
            "--no-contracts",
            "--no-duplicate-check",
            "--max-attempts",
            "1",
        )
    )
    out = capsys.readouterr().out
    assert code in (0, 1) and "attempt 1: provider completed" in out
    # The init line is kept verbatim in the hashed raw event log of the run, so the record shows what was loaded.
    logs = list((tmp_path / "h").rglob("raw-events-1.jsonl"))
    assert logs and any("evil-skill" in p.read_text(encoding="utf-8") for p in logs)


def _adapter(fake: Path, scenario: Path):
    # The fake CLI is a host process. Without this, the adapter starts Docker and the scenario never runs.
    return RealAdapter(executable=(sys.executable, str(fake), str(scenario)), host_fixture=True)


def test_the_migration_notes_no_longer_claim_a_check_that_is_not_made():
    text = (ROOT / "docs" / "verified-runs" / "migration.md").read_text(encoding="utf-8")
    assert "checked for an empty skill set" not in text
    from core.verified_runs import migration_map

    assert "checked for an empty skill set" not in Path(migration_map.__file__).read_text(
        encoding="utf-8"
    )
