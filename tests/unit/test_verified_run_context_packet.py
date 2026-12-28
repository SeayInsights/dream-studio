"""The symbol context a verified run starts with (work order c5385f7e, tasks 0c59012a and 8268e855).

``ds-rs`` is replaced by a stand-in that returns what the real binary prints (the real one is run in
``tests/install_checks/test_native_ds_rs.py``), so these test what the harness does with it: the size cap, the
first-prompt-only rule, the no-op without the binary, and the record.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from core.verified_runs import context_packet, native
from core.verified_runs.context_packet import (
    MAX_PACKET_CHARS,
    ContextTarget,
    ContextTargetError,
    build_context,
    cache_path,
    parse_target,
)
from core.verified_runs.evidence import read_record
from core.verified_runs.providers.base import RunOutcome, Usage
from core.verified_runs.check_runner import pytest_argv
from core.verified_runs.session import CheckSpec, TaskSpec, run_verified_task
from core.verified_runs.task_loop import TaskBudget


@pytest.fixture(autouse=True)
def _no_machine_git_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


def _site(path, name, start=1, end=3):
    return {"path": path, "qualname": name, "start_line": start, "end_line": end}


def _packet(file="app.py", symbol="add", source="def add(a, b):\n    return a - b\n", **extra):
    return {
        "target": _site(file, symbol),
        "source": source,
        "source_lines_omitted": 0,
        "callees": [
            {"name": "helper", "definitions": [_site("util.py", "helper")], "more_definitions": 0},
            {"name": "len", "definitions": [], "more_definitions": 0},
        ],
        "callees_omitted": 0,
        "callers": [_site("main.py", "run"), _site("tests/test_app.py", "test_add")],
        "callers_omitted": 0,
        **extra,
    }


@pytest.fixture
def fake_index(monkeypatch):
    """A binary that answers ``context`` from a table, and records what it was asked."""
    asked = []
    table = {}

    def context(root, file, symbol, cache=None):
        asked.append((Path(root), file, symbol, cache))
        if (file, symbol) not in table:
            raise native.NativeError(f"{file} defines no function {symbol}")
        return table[(file, symbol)]

    monkeypatch.setattr(native, "available", lambda: True)
    monkeypatch.setattr(native, "context", context)
    return asked, table


# ---- the target ----------------------------------------------------------------------------------------------------


def test_a_target_is_a_relative_path_and_a_function_name():
    assert parse_target("core/x.py::Klass.method") == ContextTarget("core/x.py", "Klass.method")
    assert parse_target("a\\b.py::f") == ContextTarget("a/b.py", "f")
    for bad in ("nofile", "::f", "a.py::", "../a.py::f", "/etc/a.py::f", "C:/a.py::f", "a.py::f g"):
        with pytest.raises(ContextTargetError):
            parse_target(bad)


# ---- no target, no binary: nothing changes -----------------------------------------------------------------------


def test_no_target_means_no_packet(fake_index):
    asked, _ = fake_index
    assert build_context(Path("."), []) is None
    assert asked == []


def test_without_the_binary_the_packet_is_empty_and_says_why(monkeypatch):
    monkeypatch.setattr(native, "available", lambda: False)
    monkeypatch.setattr(native, "context", lambda *a, **k: pytest.fail("the binary was run"))
    packet = build_context(Path("."), [ContextTarget("app.py", "add")])
    assert packet is not None and packet.text == ""
    assert packet.targets == [
        {"target": "app.py::add", "status": "unavailable", "reason": "ds-rs was not found"}
    ]


# ---- the text ------------------------------------------------------------------------------------------------------


def test_the_packet_carries_source_callees_callers_and_tests(fake_index):
    _, table = fake_index
    table[("app.py", "add")] = _packet()
    packet = build_context(Path("."), [ContextTarget("app.py", "add")])
    text = packet.text
    assert "return a - b" in text
    assert "- helper: util.py::helper (lines 1-3)" in text
    assert "- len: not defined in this repository" in text
    assert "Called by:\n- main.py::run" in text
    # a test caller is listed as a test, not among the callers
    assert "Tests that reach it:\n- tests/test_app.py::test_add" in text
    assert "Called by:\n- main.py::run (lines 1-3)\n- tests" not in text
    target = packet.targets[0]
    assert target["target"] == "app.py::add" and target["status"] == "included"
    assert target["chars"] == len(text) - len(context_packet._HEADER) - 2
    assert not packet.cut


def test_the_index_is_asked_with_a_cache_outside_the_clone(fake_index, tmp_path):
    asked, table = fake_index
    table[("app.py", "add")] = _packet()
    cache = cache_path(tmp_path / "home", tmp_path / "repo")
    build_context(tmp_path / "clone", [ContextTarget("app.py", "add")], cache=cache)
    assert asked == [(tmp_path / "clone", "app.py", "add", cache)]
    assert cache.parent.is_dir() and not str(cache).startswith(str(tmp_path / "clone"))


# ---- the size cap --------------------------------------------------------------------------------------------------


def test_the_packet_never_exceeds_the_cap_however_much_the_index_returns(fake_index):
    _, table = fake_index
    big = "x = 1\n" * 5000
    targets = []
    for n in range(6):
        table[("big.py", f"f{n}")] = _packet("big.py", f"f{n}", source=big)
        targets.append(ContextTarget("big.py", f"f{n}"))
    packet = build_context(Path("."), targets)
    assert len(packet.text) <= MAX_PACKET_CHARS
    assert packet.cut and "[cut to fit the size cap]" in packet.text
    statuses = [t["status"] for t in packet.targets]
    assert statuses[0] == "cut" and "cut" in statuses[1:]
    small = build_context(Path("."), targets[:1], max_chars=3000)
    assert len(small.text) <= 3000


def test_targets_past_the_limit_are_listed_as_cut_not_asked(fake_index):
    asked, table = fake_index
    targets = []
    for n in range(context_packet.MAX_TARGETS + 3):
        table[("a.py", f"f{n}")] = _packet("a.py", f"f{n}", source="pass\n")
        targets.append(ContextTarget("a.py", f"f{n}"))
    packet = build_context(Path("."), targets, max_chars=10**6)
    assert len(asked) == context_packet.MAX_TARGETS
    assert [t["status"] for t in packet.targets[-3:]] == ["cut"] * 3 and packet.cut


def test_a_target_the_index_cannot_resolve_is_recorded_and_the_others_still_run(fake_index):
    _, table = fake_index
    table[("app.py", "add")] = _packet()
    packet = build_context(
        Path("."), [ContextTarget("app.py", "missing"), ContextTarget("app.py", "add")]
    )
    assert (
        packet.targets[0]["status"] == "unavailable"
        and "defines no function" in packet.targets[0]["reason"]
    )
    assert packet.targets[1]["status"] == "included" and "return a - b" in packet.text


def test_a_malformed_answer_from_the_index_is_an_unavailable_target(fake_index, monkeypatch):
    monkeypatch.setattr(native, "context", lambda *a, **k: {"target": {}})
    packet = build_context(Path("."), [ContextTarget("app.py", "add")])
    assert packet.text == "" and packet.targets[0]["status"] == "unavailable"


# ---- through the session ---------------------------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _target_repo(tmp_path: Path) -> Path:
    target = tmp_path / "target"
    target.mkdir()
    _git(target, "init", "-q", "-b", "main")
    (target / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    _git(target, "add", "-A")
    _git(target, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    return target


class _Recorder:
    name = "scripted"

    def __init__(self):
        self.prompts: list[str] = []
        self.workspaces: list[Path] = []

    def matrix(self):
        return {}

    def mediation_problem(self, spec):
        return None

    def run(self, spec, policy, on_event=None, stop_check=None):
        self.prompts.append(spec.prompt)
        self.workspaces.append(spec.workspace)
        (spec.workspace / "app.py").write_text(
            f"def add(a, b):\n    return a - b  # {len(self.prompts)}\n", encoding="utf-8"
        )
        (spec.workspace / "test_app.py").write_text(
            "from app import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n",
            encoding="utf-8",
        )
        return RunOutcome(
            "completed", usage=Usage(), model="m", final_text="done", isolation="brokered-api"
        )


def _run(tmp_path, targets, attempts=1):
    provider = _Recorder()
    spec = TaskSpec(
        "make add add",
        require_contracts=False,
        checks=[CheckSpec("add", tuple(pytest_argv("test_app.py")))],
        budget=TaskBudget(max_attempts=attempts),
        context_targets=targets,
    )
    result = run_verified_task(
        _target_repo(tmp_path), tmp_path / "home", spec, provider, run_id="r1"
    )
    return provider, result


def test_a_named_symbol_reaches_the_first_prompt_and_the_record(fake_index, tmp_path):
    _, table = fake_index
    table[("app.py", "add")] = _packet()
    provider, result = _run(tmp_path, [ContextTarget("app.py", "add")])
    assert provider.prompts[0].startswith("make add add\n\nContext from a code index")
    assert "return a - b" in provider.prompts[0]
    notes = [p for p in read_record(result.record_path).payloads("note") if "context_packet" in p]
    assert len(notes) == 1
    recorded = notes[0]["context_packet"]
    assert recorded["text"] in provider.prompts[0] and recorded["cut"] is False
    assert recorded["targets"][0]["status"] == "included"
    # the index read the run's own clone, not the live checkout
    asked, _ = fake_index
    assert asked[0][0] == provider.workspaces[0]


def test_the_context_is_sent_on_the_first_attempt_only(fake_index, tmp_path):
    _, table = fake_index
    table[("app.py", "add")] = _packet()
    provider, _ = _run(tmp_path, [ContextTarget("app.py", "add")], attempts=3)
    assert len(provider.prompts) >= 2
    assert "Context from a code index" in provider.prompts[0]
    assert all("Context from a code index" not in p for p in provider.prompts[1:])


def test_a_run_without_targets_is_what_it_was(fake_index, tmp_path):
    asked, _ = fake_index
    provider, result = _run(tmp_path, [])
    assert provider.prompts[0] == "make add add" and asked == []
    assert not [
        p for p in read_record(result.record_path).payloads("note") if "context_packet" in p
    ]


def test_without_the_binary_the_run_is_unchanged_and_the_record_says_so(monkeypatch, tmp_path):
    monkeypatch.setattr(native, "available", lambda: False)
    provider, result = _run(tmp_path, [ContextTarget("app.py", "add")])
    assert provider.prompts[0] == "make add add"
    note = next(
        p for p in read_record(result.record_path).payloads("note") if "context_packet" in p
    )
    assert note["context_packet"]["targets"][0]["status"] == "unavailable"
