"""The owner-answered challenge for `close --force` and `attest` (work order 3a7c0f5d).

The rule that the owner must say yes, naming what is skipped, existed only as instruction text.
These tests hold the mechanism: an unanswered, expired, used, mismatched or unreadable
challenge refuses; a matching answer is consumed exactly once, before the act; and the act's
own record names the answer.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from core.config.sqlite_bootstrap import bootstrap_database
from core.work_orders import owner_challenge as oc

REPO_ROOT = Path(__file__).resolve().parents[2]
NOW = "2026-12-01T00:00:00+00:00"
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def world(tmp_path):
    home = tmp_path / "home"
    db = home / "state" / "studio.db"
    db.parent.mkdir(parents=True)
    bootstrap_database(db)
    pid, mid, wid = (str(uuid.uuid4()) for _ in range(3))
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO business_projects (project_id, name, description, status, created_at,"
        " updated_at) VALUES (?,?,?,?,?,?)",
        (pid, "P", "", "active", NOW, NOW),
    )
    conn.execute(
        "INSERT INTO business_milestones (milestone_id, project_id, title, status, order_index,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
        (mid, pid, "M", "active", 1, NOW, NOW),
    )
    conn.execute(
        "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title,"
        " description, work_order_type, status, sequence_order, created_at, updated_at,"
        " last_updated_at) VALUES (?,?,?,?,?,?,'pushed',1,?,?,?)",
        (wid, pid, mid, "WO", "desc", "cleanup", NOW, NOW, NOW),
    )
    conn.commit()
    conn.close()
    return {"home": home, "db": db, "wid": wid, "pid": pid}


def _answered(world, act="force", at=T0, **subject):
    subject = subject or ({"gates": ["tasks_done"]} if act == "force" else {"reason": "r" * 30})
    issued = oc.issue(world["wid"], act, db_path=world["db"], now=at, **subject)
    assert issued["ok"], issued
    cid = issued["challenge"]["challenge_id"]
    got = oc.answer(
        world["wid"],
        cid,
        db_path=world["db"],
        answered_by="owner",
        nonce=issued["challenge"]["nonce"],
        via="terminal",
        now=at,
    )
    assert got["ok"], got
    return cid


def _consume(world, cid, *, now=T0, act="force", **subject):
    subject = subject or ({"gates": ["tasks_done"]} if act == "force" else {"reason": "r" * 30})
    return oc.consume(
        cid, work_order_id=world["wid"], act=act, db_path=world["db"], now=now, **subject
    )


def test_an_answered_challenge_is_consumed_once_and_names_the_owner(world):
    cid = _answered(world)
    first = _consume(world, cid)
    assert first == {"ok": True, "answer": cid, "answered_by": "owner", "answered_via": "terminal"}
    second = _consume(world, cid)
    assert second["ok"] is False and "already used" in second["error"]


def test_an_unanswered_challenge_is_refused(world):
    issued = oc.issue(world["wid"], "force", db_path=world["db"], gates=["tasks_done"], now=T0)
    result = _consume(world, issued["challenge"]["challenge_id"])
    assert result["ok"] is False and "not been answered" in result["error"]


def test_an_expired_answer_is_refused(world):
    cid = _answered(world)
    late = _consume(world, cid, now=T0 + timedelta(minutes=oc.MAX_TTL_MINUTES, seconds=1))
    assert late["ok"] is False and "expired" in late["error"]


def test_the_lifetime_is_capped_at_fifteen_minutes(world):
    issued = oc.issue(
        world["wid"], "force", db_path=world["db"], gates=["a"], ttl_minutes=600, now=T0
    )
    record = issued["challenge"]
    lifetime = datetime.fromisoformat(record["expires_at"]) - datetime.fromisoformat(
        record["issued_at"]
    )
    assert lifetime <= timedelta(minutes=15)


def test_a_gate_list_that_differs_by_one_gate_is_refused_and_not_consumed(world):
    cid = _answered(world, gates=["tasks_done"])
    wrong = _consume(world, cid, gates=["tasks_done", "executable_ac"])
    assert wrong["ok"] is False and "gates" in wrong["error"]
    assert _consume(world, cid, gates=["tasks_done"])["ok"], "a mismatch must not burn the answer"


def test_gate_names_are_compared_as_names_not_as_failure_text(world):
    cid = _answered(world, gates=["tasks_done"])
    full = "tasks_done: 3 task(s) not marked done"
    assert _consume(world, cid, gates=[full, "tasks_done: again"])["ok"]


def test_a_changed_attest_reason_is_refused(world):
    cid = _answered(world, act="attest", reason="the work shipped in commit abc123, no ids")
    wrong = _consume(world, cid, act="attest", reason="a different story entirely, honest")
    assert wrong["ok"] is False and "reason" in wrong["error"]


def test_an_answer_for_one_act_cannot_authorise_another(world):
    cid = _answered(world, act="attest", reason="the work shipped in commit abc123, no ids")
    cross = _consume(world, cid, act="force", gates=["tasks_done"])
    assert cross["ok"] is False and "different act" in cross["error"]


def test_an_answer_for_one_work_order_cannot_authorise_another(world):
    cid = _answered(world)
    other = oc.consume(
        cid, work_order_id=str(uuid.uuid4()), act="force", db_path=world["db"], gates=["tasks_done"]
    )
    assert other["ok"] is False


def test_a_challenge_that_cannot_be_read_is_a_refusal_not_a_pass(world, tmp_path):
    result = oc.consume(
        "deadbeef",
        work_order_id=world["wid"],
        act="force",
        db_path=tmp_path / "no" / "such.db",
        gates=["tasks_done"],
    )
    assert result["ok"] is False
    written = oc.issue(world["wid"], "force", db_path=tmp_path / "no" / "such.db", gates=["a"])
    assert written["ok"] is False


@pytest.mark.parametrize("missing", [None, ""])
def test_no_answer_is_refused(world, missing):
    assert _consume(world, missing)["ok"] is False


def test_a_challenge_needs_a_subject(world):
    assert not oc.issue(world["wid"], "force", db_path=world["db"], gates=[])["ok"]
    assert not oc.issue(world["wid"], "attest", db_path=world["db"], reason="too short")["ok"]
    assert not oc.issue(str(uuid.uuid4()), "force", db_path=world["db"], gates=["a"])["ok"]


def test_the_limit_is_stated_in_the_output(world):
    issued = oc.issue(world["wid"], "force", db_path=world["db"], gates=["a"])
    assert "not a security boundary" in issued["limit"]


# -- through the real commands ---------------------------------------------------------


def _cli(world, *args):
    proc = subprocess.run(
        [sys.executable, "-m", "interfaces.cli.ds", "work-order", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        stdin=subprocess.DEVNULL,
        env={
            **os.environ,
            "DREAM_STUDIO_HOME": str(world["home"]),
            "DREAM_STUDIO_DB_PATH": str(world["db"]),
        },
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _json_object(text, key):
    """The JSON object in mixed stdout/stderr that carries ``key`` (warnings may precede it)."""
    decoder = json.JSONDecoder()
    for start in (i for i, c in enumerate(text) if c == "{"):
        try:
            obj, _ = decoder.raw_decode(text[start:])
        except ValueError:
            continue
        if isinstance(obj, dict) and key in obj:
            return obj
    raise AssertionError(f"no JSON object with {key!r} in: {text[:500]}")


def test_force_without_an_answer_is_refused_and_names_the_gates(world):
    code, out = _cli(world, "close", world["wid"], "--force")
    assert code == 1, out
    refusal = _json_object(out, "gates_to_skip")
    assert "owner answer" in refusal["error"]
    assert "executable_ac" in refusal["gates_to_skip"], "a forced close skips the criteria"
    assert "work-order challenge" in refusal["next_command"]
    conn = sqlite3.connect(str(world["db"]))
    status = conn.execute(
        "SELECT status FROM business_work_orders WHERE work_order_id=?", (world["wid"],)
    ).fetchone()[0]
    conn.close()
    assert status == "pushed", "a refused force must not close the work order"


def _force_close(world, answer):
    from core.work_orders.close import close_work_order

    return close_work_order(
        work_order_id=world["wid"],
        force=True,
        source_root=REPO_ROOT,
        dream_studio_home=world["home"],
        planning_root=world["home"] / "planning",
        owner_answer=answer,
        require_owner_answer=True,
    )


def test_force_with_a_matching_answer_closes_once_and_the_answer_is_recorded(world):
    refusal = _force_close(world, None)
    assert refusal["ok"] is False
    gates = refusal["gates_to_skip"]

    cid = _answered(world, at=datetime.now(UTC), gates=gates)
    # A WRONG LIST FIRST: one gate short is refused, and the work order stays open.
    short = _answered(world, at=datetime.now(UTC), gates=gates[:-1] or ["x"])
    assert _force_close(world, short)["ok"] is False

    closed = _force_close(world, cid)
    assert closed["ok"] is True, closed
    assert closed["forced"] and closed["owner_answer"] == cid


def test_a_used_answer_cannot_force_a_second_close(world):
    gates = _force_close(world, None)["gates_to_skip"]
    cid = _answered(world, at=datetime.now(UTC), gates=gates)
    assert oc.consume(
        cid, work_order_id=world["wid"], act="force", db_path=world["db"], gates=gates
    )["ok"]
    again = _force_close(world, cid)
    assert again["ok"] is False and "already used" in again["error"]


def test_programmatic_force_keeps_its_behaviour_when_the_answer_is_not_required(world):
    from core.work_orders.close import close_work_order

    result = close_work_order(
        work_order_id=world["wid"],
        force=True,
        source_root=REPO_ROOT,
        dream_studio_home=world["home"],
        planning_root=world["home"] / "planning",
    )
    assert result["ok"] is True and "owner_answer" not in result


def test_attest_without_an_answer_is_refused_and_stores_no_verdict(world):
    code, out = _cli(world, "attest", world["wid"], "--reason", "the work shipped, trust me")
    assert code == 1 and "owner answer" in out.lower(), out
    conn = sqlite3.connect(str(world["db"]))
    stored = conn.execute(
        "SELECT COUNT(*) FROM business_work_order_artifacts WHERE kind='review_verdict'"
    ).fetchone()[0]
    conn.close()
    assert stored == 0


def test_the_answer_command_needs_a_terminal(world):
    issued = oc.issue(world["wid"], "force", db_path=world["db"], gates=["tasks_done"])
    cid = issued["challenge"]["challenge_id"]
    code, out = _cli(world, "challenge-answer", world["wid"], cid)
    assert code == 1 and "terminal" in out.lower(), out
    record = oc.show(world["wid"], cid, db_path=world["db"])["challenge"]
    assert record["state"] == "issued", "no terminal, no answer"


def test_attest_with_a_matching_answer_records_it_and_cannot_be_replayed(world):
    from core.work_orders.verify_main import attest_work_order

    reason = "the work shipped in commit abc123 and no id names it"
    cid = _answered(world, act="attest", at=datetime.now(UTC), reason=reason)
    done = attest_work_order(
        work_order_id=world["wid"],
        reason=reason,
        source_root=REPO_ROOT,
        dream_studio_home=world["home"],
        planning_root=world["home"] / "planning",
        owner_answer=cid,
        require_owner_answer=True,
    )
    assert done["ok"], done
    assert done["owner_answer"] == cid
    verdict = json.loads(
        __import__("core.work_orders.artifacts", fromlist=["x"]).get_wo_artifact(
            world["wid"], "review_verdict", db_path=world["db"]
        )
    )
    assert verdict["owner_answer"] == cid

    replay = attest_work_order(
        work_order_id=world["wid"],
        reason=reason,
        source_root=REPO_ROOT,
        dream_studio_home=world["home"],
        planning_root=world["home"] / "planning",
        owner_answer=cid,
        require_owner_answer=True,
    )
    assert replay["ok"] is False and "already used" in replay["error"]
