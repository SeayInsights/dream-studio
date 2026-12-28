"""Per-turn run telemetry (work order 7a4669cb, task 6348675e): derived from the raw stream, stored in the record,
re-derived by the evidence gate. The CLI is the scripted stand-in; no model, network or operator home is involved.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from core.verified_runs.evidence import EvidenceStore, read_record
from core.verified_runs.providers.claude_code import ClaudeCodeAdapter
from core.verified_runs.session import TaskSpec, run_verified_task
from core.verified_runs.task_loop import TaskBudget
from core.verified_runs.telemetry import normalize_claude_stream, verify_telemetry
from core.verified_runs.verdict import gate_evidence

ROOT = Path(__file__).resolve().parents[2]
FAKE = ROOT / "tests" / "fixtures" / "verified_runs" / "fake_claude.py"


@pytest.fixture(autouse=True)
def _no_machine_git_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


def _assistant(mid, blocks, usage=None, model="m1", stop="tool_use"):
    message = {
        "id": mid,
        "role": "assistant",
        "model": model,
        "content": blocks,
        "stop_reason": stop,
    }
    if usage is not None:
        message["usage"] = usage
    return {"type": "assistant", "message": message}


def _tool_use(tid, name="Read"):
    return {"type": "tool_use", "id": tid, "name": name, "input": {"file_path": "a.py"}}


def _tool_result(tid, error=False):
    return {
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": tid, "is_error": error, "content": "x"}
            ],
        },
    }


def _retry(attempt, status=529):
    return {
        "type": "system",
        "subtype": "api_retry",
        "attempt": attempt,
        "max_retries": 10,
        "retry_delay_ms": 500 * attempt,
        "error_status": status,
        "error": "overloaded",
    }


def _usage(i, o, cr=0, cc=0):
    return {
        "input_tokens": i,
        "output_tokens": o,
        "cache_read_input_tokens": cr,
        "cache_creation_input_tokens": cc,
    }


# The stream a two-call run produces: turn 0 thinks and calls two tools (one line per block, one shared message id),
# one fails; the CLI retries twice; turn 1 answers.
STREAM = [
    json.dumps(o)
    for o in (
        {"type": "system", "subtype": "init", "model": "m1"},
        _assistant("msg_1", [{"type": "text", "text": "looking"}], _usage(10, 1)),
        _assistant("msg_1", [_tool_use("t1")], _usage(10, 40)),
        _assistant("msg_1", [_tool_use("t2", "Edit")], _usage(10, 55, cr=100, cc=7)),
        _tool_result("t1"),
        _tool_result("t2", error=True),
        _retry(1),
        _retry(2, status=500),
        _assistant("msg_2", [{"type": "text", "text": "done"}], _usage(30, 9), stop="end_turn"),
        {"type": "result", "subtype": "success"},
    )
]


def test_a_stream_becomes_per_turn_usage_tool_calls_and_retries():
    t = normalize_claude_stream(STREAM)
    assert [x["message_id"] for x in t["turns"]] == ["msg_1", "msg_2"]
    first, second = t["turns"]
    # one model message spread over three lines is ONE turn, with the final figures of its last line
    assert first["usage"] == {
        "input_tokens": 10,
        "output_tokens": 55,
        "cache_read_tokens": 100,
        "cache_creation_tokens": 7,
    }
    assert [(c["name"], c["is_error"]) for c in first["tool_calls"]] == [
        ("Read", False),
        ("Edit", True),
    ]
    assert first["stop_reason"] == "tool_use" and second["stop_reason"] == "end_turn"
    assert second["usage"]["output_tokens"] == 9 and second["tool_calls"] == []
    # a retry belongs to the turn it delayed
    assert [(r["before_turn"], r["attempt"], r["status"], r["delay_ms"]) for r in t["retries"]] == [
        (1, 1, 529, 500),
        (1, 2, 500, 1000),
    ]
    totals = t["totals"]
    assert (totals["turns"], totals["tool_calls"], totals["tool_errors"], totals["retries"]) == (
        2,
        2,
        1,
        2,
    )
    assert totals["output_tokens"] == 64 and totals["input_tokens"] == 40


def test_what_the_provider_did_not_report_is_none_not_zero_and_odd_lines_are_counted():
    lines = [
        json.dumps(_assistant("m", [_tool_use("a")])),  # no usage at all
        "not json",
        json.dumps([1, 2]),
        json.dumps(_tool_result("ghost")),  # a result for a call never made
        json.dumps(_assistant("n", [], {"input_tokens": -5, "output_tokens": True})),
    ]
    t = normalize_claude_stream(lines)
    assert t["turns"][0]["usage"]["output_tokens"] is None
    assert t["turns"][1]["usage"]["input_tokens"] is None  # negative and bool are not quantities
    assert t["totals"]["output_tokens"] is None
    assert t["totals"]["unreadable_lines"] == 2 and t["totals"]["orphan_tool_results"] == 1
    assert t["totals"]["tool_calls_without_result"] == 1
    assert normalize_claude_stream([])["totals"]["turns"] == 0


def test_a_message_without_an_id_is_its_own_turn():
    lines = [json.dumps(_assistant(None, [{"type": "text", "text": "a"}])) for _ in range(2)]
    assert normalize_claude_stream(lines)["totals"]["turns"] == 2


def _target(tmp_path: Path) -> Path:
    target = tmp_path / "target"
    target.mkdir()
    for args in (("init", "-q", "-b", "main"),):
        subprocess.run(["git", *args], cwd=target, check=True, capture_output=True)
    (target / "README.md").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=target, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base"],
        cwd=target,
        check=True,
        capture_output=True,
    )
    return target


def _adapter(tmp_path: Path) -> ClaudeCodeAdapter:
    steps = [{"emit": json.loads(line)} for line in STREAM[1:-1]] + [{"result": {}}]
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps({"steps": steps}), encoding="utf-8")
    return ClaudeCodeAdapter(
        executable=(sys.executable, str(FAKE), str(scenario)), host_fixture=True
    )


def _run(tmp_path: Path):
    return run_verified_task(
        _target(tmp_path),
        tmp_path / "home",
        TaskSpec("do it", budget=TaskBudget(max_attempts=1), require_contracts=False),
        _adapter(tmp_path),
        run_id="tele",
    )


def test_a_real_adapter_run_stores_the_telemetry_in_the_record_and_the_gate_re_derives_it(tmp_path):
    result = _run(tmp_path)
    record = read_record(result.record_path)
    entries = record.payloads("telemetry")
    assert len(entries) == 1 and entries[0]["attempt"] == 1
    assert entries[0]["event_log"] == "raw-events-1.jsonl"
    assert entries[0]["totals"]["turns"] == 2 and entries[0]["totals"]["retries"] == 2
    assert entries[0]["totals"]["tool_errors"] == 1
    assert verify_telemetry(record) is None
    assert gate_evidence(record).state == "pass"


def test_a_telemetry_entry_that_the_raw_log_does_not_yield_fails_the_evidence_gate(tmp_path):
    result = _run(tmp_path)
    store = EvidenceStore(result.record_path)
    forged = dict(read_record(result.record_path).payloads("telemetry")[0])
    forged["totals"] = {
        **forged["totals"],
        "retries": 0,
    }  # the retries are hidden; the raw log still holds them
    store.append("telemetry", forged)
    record = read_record(result.record_path)
    assert "does not match" in (verify_telemetry(record) or "")
    gate = gate_evidence(record)
    assert gate.state == "fail" and "does not match" in gate.detail


def test_a_telemetry_entry_whose_raw_log_is_gone_fails_the_evidence_gate(tmp_path):
    result = _run(tmp_path)
    (result.record_path.with_name("raw-events-1.jsonl")).unlink()
    record = read_record(result.record_path)
    assert "missing" in (verify_telemetry(record) or "")
