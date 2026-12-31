"""``ds work-order close --message`` closes with no gate, so it needs the operator.

Rule ``tests-run-by-a-different-agent``: a close in words runs no check, no review and no
verifier, which makes it the one door an author could use to certify its own work. Operator
policy (2026-12-30): an agent-run message close is refused unless

- it names one of the allow-listed reason kinds (``duplicate``, ``already-concluded``,
  ``superseded-by-operator-decision``), AND
- the operator has authorised it for THIS work order and THIS kind: a grant they recorded from a
  terminal (``ds work-order grant-close``), or a sign-off of the exact message through the owner
  challenge (``challenge --message-close`` answered with ``challenge-answer``).

Every test drives the real close over a temporary home; the operator is whatever the test lets
past ``_confirm_challenge``, the one place the CLI asks for a real terminal.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from core.verified_runs.run_id import RUN_ID_ENV
from tests.helpers.authority_home import (
    authority_home,
    close,
    seed_work_order,
    spooled,
    status,
)

_WORDS = "The operator closed this because the same work landed under another work order."


@pytest.fixture
def authority(tmp_path, monkeypatch):
    yield from authority_home(tmp_path, monkeypatch)


def _cli(home, *argv) -> int:
    from interfaces.cli.ds import main

    return main(["--home", str(home), "work-order", *argv])


def _operator_at_a_terminal(monkeypatch, confirms: bool = True) -> None:
    monkeypatch.setattr(
        "interfaces.cli.commands.work_order_lifecycle._confirm_challenge",
        lambda text, challenge_id: confirms,
    )


def _grant(home, wo, kind, monkeypatch) -> None:
    _operator_at_a_terminal(monkeypatch)
    assert _cli(home, "grant-close", wo, "--reason-kind", kind, "--reason", _WORDS) == 0


def _message_close(home, wo, *, kind="duplicate", message=_WORDS, **kwargs):
    return close(home, wo, operator_message=message, reason_kind=kind, **kwargs)


def _artifacts(db, wo, like):
    conn = sqlite3.connect(str(db))
    try:
        return [
            json.loads(r[0])
            for r in conn.execute(
                "SELECT content FROM business_work_order_artifacts WHERE work_order_id = ?"
                " AND instance_key LIKE ?",
                (wo, like),
            )
        ]
    finally:
        conn.close()


def test_a_message_close_with_no_grant_is_refused_and_names_the_grant_command(authority):
    home, db = authority
    wo, _tasks = seed_work_order(db, home)

    refused = _message_close(home, wo)

    assert refused["ok"] is False
    assert "needs the operator" in refused["error"]
    assert f"ds work-order grant-close {wo} --reason-kind duplicate" in refused["grant_command"]
    assert "--message-close" in refused["signoff_command"]
    assert status(db, wo) == "pushed", "a refused close must leave the work order where it was"
    assert spooled(home, "work_order.closed") == []


@pytest.mark.parametrize("kind", [None, "", "because-i-said-so", "Duplicate", "done"])
def test_a_message_close_with_no_allow_listed_reason_kind_is_refused(authority, monkeypatch, kind):
    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    _grant(home, wo, "duplicate", monkeypatch)

    refused = _message_close(home, wo, kind=kind)

    assert refused["ok"] is False and "--reason-kind must be one of" in refused["error"]
    for allowed in ("duplicate", "already-concluded", "superseded-by-operator-decision"):
        assert allowed in refused["error"]
    assert status(db, wo) == "pushed"


def test_a_grant_for_another_reason_kind_does_not_open_the_close(authority, monkeypatch):
    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    _grant(home, wo, "already-concluded", monkeypatch)

    refused = _message_close(home, wo, kind="duplicate")

    assert refused["ok"] is False and "'duplicate'" in refused["error"]
    assert status(db, wo) == "pushed"
    [grant] = _artifacts(db, wo, "close_grant:%")
    assert grant["state"] == "granted", "a refused close must not spend the grant"


def test_a_grant_is_for_one_work_order(authority, monkeypatch):
    home, db = authority
    granted, _tasks = seed_work_order(db, home)
    other, _tasks = seed_work_order(db, home)
    _grant(home, granted, "duplicate", monkeypatch)

    assert _message_close(home, other)["ok"] is False
    assert status(db, other) == "pushed"


def test_a_grant_for_the_kind_closes_and_records_who_authorised_it(authority, monkeypatch):
    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    _grant(home, wo, "duplicate", monkeypatch)
    [grant] = _artifacts(db, wo, "close_grant:%")
    assert grant["state"] == "granted" and grant["reason"] == _WORDS and grant["granted_by"]

    monkeypatch.setenv(RUN_ID_ENV, "r-agent")
    closed = _message_close(home, wo)

    assert closed["ok"] is True, closed
    assert status(db, wo) == "closed"
    assert closed["reason_kind"] == "duplicate" and closed["grant_id"] == grant["grant_id"]
    [event] = spooled(home, "work_order.closed")
    assert event["payload"]["reason_kind"] == "duplicate"
    assert event["payload"]["grant_id"] == grant["grant_id"]
    assert event["payload"]["closed_by_run"] == "r-agent"
    assert event["trace"]["author_run"] == "r-agent"
    [decision] = _artifacts(db, wo, "close")
    assert decision["reason_kind"] == "duplicate" and decision["grant_id"] == grant["grant_id"]
    [spent] = _artifacts(db, wo, "close_grant:%")
    assert spent["state"] == "used"


def test_a_grant_is_spent_by_the_close_it_authorises(authority, monkeypatch):
    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    _grant(home, wo, "duplicate", monkeypatch)
    assert _message_close(home, wo)["ok"] is True

    from core.work_orders.close_grant import consume

    again = consume(wo, "duplicate", db_path=db)
    assert again["ok"] is False and "has not granted" in again["error"]


def test_an_unlaunched_message_close_records_its_run_as_unknown(authority, monkeypatch):
    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    _grant(home, wo, "already-concluded", monkeypatch)
    monkeypatch.delenv(RUN_ID_ENV, raising=False)

    assert _message_close(home, wo, kind="already-concluded")["ok"] is True
    [event] = spooled(home, "work_order.closed")
    assert event["payload"]["closed_by_run"] == "unknown"


def test_an_agent_cannot_create_a_grant(authority, monkeypatch, capsys):
    """``grant-close`` asks for a real terminal. An agent's shell has none, so it writes nothing,
    and ``close`` carries no argument that supplies a grant."""
    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    monkeypatch.setenv(RUN_ID_ENV, "r-agent")

    assert _cli(home, "grant-close", wo, "--reason-kind", "duplicate", "--reason", _WORDS) == 1
    assert "needs the operator at a terminal" in capsys.readouterr().out
    assert _artifacts(db, wo, "close_grant:%") == []
    assert _message_close(home, wo)["ok"] is False
    assert status(db, wo) == "pushed"

    from interfaces.cli.ds import build_parser

    close_flags = {
        a.dest
        for a in build_parser()
        ._subparsers._group_actions[0]
        .choices["work-order"]
        ._subparsers._group_actions[0]
        .choices["close"]
        ._actions
    }
    assert not {d for d in close_flags if "grant" in d}, close_flags


def test_a_grant_needs_a_known_kind_and_the_operators_words(authority):
    from core.work_orders.close_grant import grant

    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    via = "terminal"
    assert grant(wo, "because", _WORDS, db_path=db, granted_by="op", via=via)["ok"] is False
    assert grant(wo, "duplicate", "ok", db_path=db, granted_by="op", via=via)["ok"] is False
    assert grant(wo, "duplicate", _WORDS, db_path=db, granted_by="", via=via)["ok"] is False
    assert (
        grant("no-such-wo", "duplicate", _WORDS, db_path=db, granted_by="op", via=via)["ok"]
        is False
    )
    assert _artifacts(db, wo, "close_grant:%") == []


def test_the_signoff_path_closes_when_the_operator_signs_off_this_message(
    authority, monkeypatch, capsys
):
    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    monkeypatch.setenv(RUN_ID_ENV, "r-agent")

    assert (
        _cli(
            home,
            "challenge",
            wo,
            "--message-close",
            "--reason-kind",
            "superseded-by-operator-decision",
            "--reason",
            _WORDS,
        )
        == 0
    )
    challenge = json.loads(capsys.readouterr().out)["challenge"]
    cid = challenge["challenge_id"]

    # Not answered: the agent holding the id is not the operator.
    unanswered = _message_close(home, wo, kind="superseded-by-operator-decision", owner_answer=cid)
    assert unanswered["ok"] is False and "has not been answered" in unanswered["error"]

    _operator_at_a_terminal(monkeypatch)
    assert _cli(home, "challenge-answer", wo, cid) == 0
    capsys.readouterr()

    for wrong in (
        {"message": "A different message than the one the operator signed off, entirely."},
        {"kind": "duplicate"},
    ):
        refused = _message_close(
            home,
            wo,
            kind=wrong.get("kind", "superseded-by-operator-decision"),
            message=wrong.get("message", _WORDS),
            owner_answer=cid,
        )
        assert refused["ok"] is False, refused
    assert status(db, wo) == "pushed"

    closed = _message_close(home, wo, kind="superseded-by-operator-decision", owner_answer=cid)
    assert closed["ok"] is True, closed
    assert closed["signoff"] == cid and closed["signed_off_by"]
    [event] = spooled(home, "work_order.closed")
    assert event["payload"]["signoff"] == cid
    assert event["payload"]["reason_kind"] == "superseded-by-operator-decision"
    assert event["payload"]["closed_by_run"] == "r-agent"
    [decision] = _artifacts(db, wo, "close")
    assert decision["signoff"] == cid and decision["message"] == _WORDS


def test_a_signoff_is_spent_once(authority, monkeypatch, capsys):
    home, db = authority
    first, _tasks = seed_work_order(db, home)
    second, _tasks = seed_work_order(db, home)
    _operator_at_a_terminal(monkeypatch)
    assert (
        _cli(
            home,
            "challenge",
            first,
            "--message-close",
            "--reason-kind",
            "duplicate",
            "--reason",
            _WORDS,
        )
        == 0
    )
    cid = json.loads(capsys.readouterr().out)["challenge"]["challenge_id"]
    assert _cli(home, "challenge-answer", first, cid) == 0
    assert _message_close(home, first, owner_answer=cid)["ok"] is True
    assert _message_close(home, second, owner_answer=cid)["ok"] is False
    assert status(db, second) == "pushed"


def test_a_message_close_is_never_an_independently_verified_close(authority, monkeypatch):
    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    _grant(home, wo, "duplicate", monkeypatch)

    closed = _message_close(home, wo)

    assert closed["ok"] is True
    assert closed["independently_verified"] is False
    assert closed["graders_convened"] is False and closed["tasks_left_open"] == 2
    [event] = spooled(home, "work_order.closed")
    assert event["payload"]["independently_verified"] is False
    [decision] = _artifacts(db, wo, "close")
    assert decision["independently_verified"] is False


def test_a_legacy_work_order_needs_a_grant_and_cannot_be_closed_by_verify_run(
    authority, monkeypatch, capsys
):
    """Every work order done before the author stamp has unstamped events. It is not special-cased:
    verify-run refuses it (the author is unknown), and a message close needs a grant."""
    from tests.helpers.independent_runner import record_authors

    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    record_authors(db, wo, author=None)  # events that predate the stamp
    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE business_tasks SET status = 'complete' WHERE work_order_id = ?", (wo,))
    conn.commit()
    conn.close()

    monkeypatch.delenv(RUN_ID_ENV, raising=False)
    assert _cli(home, "verify-run", wo) == 1
    assert "AUTHOR is unknown" in capsys.readouterr().out
    assert status(db, wo) == "pushed"

    assert _message_close(home, wo)["ok"] is False
    _grant(home, wo, "already-concluded", monkeypatch)
    assert _message_close(home, wo, kind="already-concluded")["ok"] is True


def test_the_cli_refuses_a_message_close_without_a_known_reason_kind(authority, capsys):
    home, db = authority
    wo, _tasks = seed_work_order(db, home)

    assert _cli(home, "close", wo, "--message", _WORDS) == 1
    assert "--reason-kind must be one of" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        _cli(home, "close", wo, "--message", _WORDS, "--reason-kind", "because")
    assert status(db, wo) == "pushed"


# ---- an ask raised from a chat (work order 510a1093) ---------------------------------------------
#
# The operator's yes in a chat reaches the agent as text, and text is what the agent can write, so
# nothing accepts it. An ask is confirmed at a real terminal (``challenge-answer``), or in Claude
# Code's own question prompt (work order ef81f57c, below). These tests drive the real CLI over a
# temp home; the terminal is the one seam, ``_confirm_challenge``, exactly as for ``grant-close``
# above.


def _ask(home, wo, capsys, *, act="message-close", kind="duplicate", words=_WORDS, gates=None):
    argv = ["ask-operator", wo, "--act", act]
    if act != "force-close":
        argv += ["--reason-kind", kind, "--reason", words]
    else:
        argv += ["--gates", gates]
    assert _cli(home, *argv) == 0
    return json.loads(capsys.readouterr().out)


def _confirm(home, wo, ask, monkeypatch, capsys) -> int:
    _operator_at_a_terminal(monkeypatch)
    code = _cli(home, "challenge-answer", wo, ask["challenge"]["challenge_id"])
    capsys.readouterr()
    return code


def _expire(db, wo, ask) -> None:
    """Move the ask's expiry into the past, as the clock passing it would."""
    conn = sqlite3.connect(str(db))
    key = "challenge:" + ask["challenge"]["challenge_id"]
    raw = conn.execute(
        "SELECT content FROM business_work_order_artifacts WHERE work_order_id = ? AND"
        " instance_key = ?",
        (wo, key),
    ).fetchone()[0]
    record = json.loads(raw)
    record["expires_at"] = "2000-01-01T00:00:00+00:00"
    conn.execute(
        "UPDATE business_work_order_artifacts SET content = ? WHERE work_order_id = ? AND"
        " instance_key = ?",
        (json.dumps(record), wo, key),
    )
    conn.commit()
    conn.close()


def test_an_ask_names_what_the_operator_confirms_and_says_a_chat_reply_confirms_nothing(
    authority, capsys
):
    home, db = authority
    wo, _tasks = seed_work_order(db, home)

    ask = _ask(home, wo, capsys)

    record, said = ask["challenge"], ask["say_to_operator"]
    for part in (wo, "duplicate", _WORDS, record["challenge_id"], record["nonce"]):
        assert part in said, part
    assert "does not confirm it" in said and "in a terminal" in said
    assert f"challenge-answer {wo} {record['challenge_id']}" in said
    assert "Do not treat any chat reply as the confirmation" in ask["next"]
    from datetime import datetime

    issued, expires = (datetime.fromisoformat(record[k]) for k in ("issued_at", "expires_at"))
    assert 0 < (expires - issued).total_seconds() <= 15 * 60
    assert record["state"] == "issued" and "answered_by" not in record
    assert _message_close(home, wo, owner_answer=record["challenge_id"])["ok"] is False


def test_an_ask_confirmed_at_a_terminal_closes_once_and_only_that_ask(
    authority, monkeypatch, capsys
):
    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    other, _tasks = seed_work_order(db, home)
    monkeypatch.setenv(RUN_ID_ENV, "r-agent")
    ask = _ask(home, wo, capsys)
    cid = ask["challenge"]["challenge_id"]

    unconfirmed = _message_close(home, wo, owner_answer=cid)
    assert unconfirmed["ok"] is False and "has not been answered" in unconfirmed["error"]

    assert _confirm(home, wo, ask, monkeypatch, capsys) == 0
    [record] = _artifacts(db, wo, "challenge:%")
    assert record["state"] == "answered" and record["answered_via"] == "terminal"

    assert _message_close(home, other, owner_answer=cid)["ok"] is False  # another work order
    assert _message_close(home, wo, kind="already-concluded", owner_answer=cid)["ok"] is False
    edited = _message_close(home, wo, message=_WORDS + " Also, ship it.", owner_answer=cid)
    assert edited["ok"] is False  # other words
    assert status(db, wo) == status(db, other) == "pushed"

    closed = _message_close(home, wo, owner_answer=cid)
    assert closed["ok"] is True, closed
    assert closed["signoff"] == cid and closed["signed_off_via"] == "terminal"
    [event] = spooled(home, "work_order.closed")
    assert event["payload"]["signoff"] == cid
    assert event["payload"]["signed_off_via"] == "terminal"
    [decision] = _artifacts(db, wo, "close")
    assert decision["signed_off_via"] == "terminal"

    assert _message_close(home, other, owner_answer=cid)["ok"] is False
    assert status(db, other) == "pushed"
    from core.work_orders.owner_challenge import consume

    replay = consume(
        cid,
        work_order_id=wo,
        act="message_close",
        db_path=db,
        reason=_WORDS,
        reason_kind="duplicate",
    )
    assert replay["ok"] is False and "already used" in replay["error"]


def test_a_grant_ask_confirmed_at_a_terminal_is_one_grant_for_that_kind_and_work_order(
    authority, monkeypatch, capsys
):
    from core.work_orders.close_grant import answer_grant_ask

    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    other, _tasks = seed_work_order(db, home)
    ask = _ask(home, wo, capsys, act="grant-close", kind="already-concluded")
    cid = ask["challenge"]["challenge_id"]

    assert _message_close(home, wo, kind="already-concluded")["ok"] is False
    assert _artifacts(db, wo, "close_grant:%") == [], "an ask is not a grant until it is confirmed"

    assert _confirm(home, wo, ask, monkeypatch, capsys) == 0
    [grant] = _artifacts(db, wo, "close_grant:%")
    assert grant["ask_id"] == cid and grant["granted_via"] == "terminal"
    assert grant["reason"] == _WORDS and grant["state"] == "granted"

    assert _message_close(home, other, kind="already-concluded")["ok"] is False
    assert _message_close(home, wo, kind="duplicate")["ok"] is False
    closed = _message_close(home, wo, kind="already-concluded")
    assert closed["ok"] is True, closed
    assert closed["granted_via"] == "terminal" and closed["grant_id"] == grant["grant_id"]
    [event] = spooled(home, "work_order.closed")
    assert event["payload"]["granted_via"] == "terminal"

    # Spent twice over: the grant by the close, the ask by the grant it made.
    assert _message_close(home, wo, kind="already-concluded")["ok"] is False
    again = answer_grant_ask(
        wo, cid, db_path=db, answered_by="op", nonce=ask["challenge"]["nonce"], via="terminal"
    )
    assert again["ok"] is False and "used, not issued" in again["error"]
    assert _confirm(home, wo, ask, monkeypatch, capsys) == 1
    assert len(_artifacts(db, wo, "close_grant:%")) == 1


def test_a_force_close_ask_names_the_gates_and_records_how_it_was_confirmed(
    authority, monkeypatch, capsys
):
    from core.work_orders.owner_challenge import consume

    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    ask = _ask(home, wo, capsys, act="force-close", gates="tasks_done,executable_ac")
    assert "FORCE-CLOSE, skipping these gates: executable_ac, tasks_done" in ask["say_to_operator"]
    assert _confirm(home, wo, ask, monkeypatch, capsys) == 0

    cid = ask["challenge"]["challenge_id"]
    wrong = consume(cid, work_order_id=wo, act="force", db_path=db, gates=["tasks_done"])
    assert wrong["ok"] is False
    spent = consume(
        cid, work_order_id=wo, act="force", db_path=db, gates=["executable_ac", "tasks_done"]
    )
    assert spent["ok"] is True and spent["answered_via"] == "terminal"


def test_an_agent_cannot_confirm_its_own_ask(authority, monkeypatch, capsys):
    """No terminal, no confirmation; a source nobody can prove is not recordable; and the
    agent's own words ("the operator said yes") are not an argument anything accepts."""
    from core.work_orders import owner_challenge
    from interfaces.cli.ds import build_parser

    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    monkeypatch.setenv(RUN_ID_ENV, "r-agent")
    ask = _ask(home, wo, capsys)
    record = ask["challenge"]
    cid = record["challenge_id"]

    assert _cli(home, "challenge-answer", wo, cid) == 1  # the agent's shell has no terminal
    assert "needs the owner at a terminal" in capsys.readouterr().out
    for source in ("chat", "", "terminal ", "Harness-Prompt"):
        refused = owner_challenge.answer(
            wo, cid, db_path=db, answered_by="agent", nonce=record["nonce"], via=source
        )
        assert refused["ok"] is False and "confirmation source" in refused["error"], source
    bare = owner_challenge.answer(
        wo, cid, db_path=db, answered_by="agent", nonce=record["nonce"], via="harness-prompt"
    )
    assert bare["ok"] is False and "carries what the harness reported" in bare["error"]
    [stored] = _artifacts(db, wo, "challenge:%")
    assert stored["state"] == "issued" and "answered_by" not in stored
    assert _message_close(home, wo, owner_answer=cid)["ok"] is False
    assert status(db, wo) == "pushed"

    close_flags = {
        a.dest
        for a in build_parser()
        ._subparsers._group_actions[0]
        .choices["work-order"]
        ._subparsers._group_actions[0]
        .choices["close"]
        ._actions
    }
    assert not {d for d in close_flags if "confirm" in d or "chat" in d or "operator_said" in d}


def test_an_answer_for_another_nonce_or_an_expired_ask_confirms_nothing(authority, capsys):
    from core.work_orders import owner_challenge

    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    ask = _ask(home, wo, capsys)
    cid, nonce = ask["challenge"]["challenge_id"], ask["challenge"]["nonce"]

    for wrong in (None, "", "0" * 32, nonce[:-1], nonce + "0"):
        refused = owner_challenge.answer(
            wo,
            cid,
            db_path=db,
            answered_by="op",
            nonce=wrong,  # type: ignore[arg-type]
            via="terminal",
        )
        assert refused["ok"] is False and "nonce" in refused["error"], wrong
    [stored] = _artifacts(db, wo, "challenge:%")
    assert stored["state"] == "issued"

    _expire(db, wo, ask)
    late = owner_challenge.answer(
        wo, cid, db_path=db, answered_by="op", nonce=nonce, via="terminal"
    )
    assert late["ok"] is False and "expired" in late["error"]
    assert _message_close(home, wo, owner_answer=cid)["ok"] is False
    assert status(db, wo) == "pushed"


def test_a_confirmation_that_expires_before_the_close_is_refused(authority, monkeypatch, capsys):
    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    ask = _ask(home, wo, capsys)
    assert _confirm(home, wo, ask, monkeypatch, capsys) == 0

    _expire(db, wo, ask)

    refused = _message_close(home, wo, owner_answer=ask["challenge"]["challenge_id"])
    assert refused["ok"] is False and "expired" in refused["error"]
    assert status(db, wo) == "pushed"


@pytest.mark.parametrize(
    "argv",
    [
        ["--act", "message-close", "--reason-kind", "duplicate", "--reason", "too short"],
        ["--act", "grant-close", "--reason", _WORDS],
        ["--act", "force-close"],
    ],
)
def test_an_ask_with_no_complete_subject_writes_nothing(authority, capsys, argv):
    home, db = authority
    wo, _tasks = seed_work_order(db, home)

    assert _cli(home, "ask-operator", wo, *argv) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    assert _artifacts(db, wo, "challenge:%") == []


# ---- how the confirmation is recorded on each act, and what a grant is --------------------------


def test_a_force_close_through_the_cli_records_how_the_operator_confirmed(
    authority, monkeypatch, capsys
):
    home, db = authority
    wo, _tasks = seed_work_order(db, home)

    assert _cli(home, "close", wo, "--force") == 1
    gates = ",".join(json.loads(capsys.readouterr().out)["gates_to_skip"])
    ask = _ask(home, wo, capsys, act="force-close", gates=gates)
    cid = ask["challenge"]["challenge_id"]
    assert _confirm(home, wo, ask, monkeypatch, capsys) == 0

    assert _cli(home, "close", wo, "--force", "--owner-answer", cid) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["owner_answer"] == cid and result["owner_answer_via"] == "terminal"
    bypassed = spooled(home, "gate.bypassed")
    answered = [e["payload"] for e in bypassed if e["payload"].get("owner_answer") == cid]
    assert answered and all(p["owner_answer_via"] == "terminal" for p in answered)
    assert status(db, wo) == "closed"


def test_an_attest_through_the_cli_records_how_the_operator_confirmed(
    authority, monkeypatch, capsys
):
    from core.work_orders.artifacts import get_wo_artifact

    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    reason = "The work shipped in commit abc123 and no work order id names it."
    _operator_at_a_terminal(monkeypatch)
    assert _cli(home, "challenge", wo, "--attest", "--reason", reason) == 0
    cid = json.loads(capsys.readouterr().out)["challenge"]["challenge_id"]
    assert _cli(home, "challenge-answer", wo, cid) == 0
    capsys.readouterr()

    assert _cli(home, "attest", wo, "--reason", reason, "--owner-answer", cid) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["owner_answer"] == cid and result["owner_answer_via"] == "terminal"
    verdict = json.loads(get_wo_artifact(wo, "review_verdict", db_path=db))
    assert verdict["owner_answer"] == cid and verdict["owner_answer_via"] == "terminal"


def test_a_grant_records_a_source_that_can_be_proved_and_nothing_else(authority):
    from core.work_orders.close_grant import grant

    home, db = authority
    wo, _tasks = seed_work_order(db, home)

    for via in ("chat", "harness-prompt", "", "Terminal"):
        refused = grant(wo, "duplicate", _WORDS, db_path=db, granted_by="op", via=via)
        assert refused["ok"] is False and "confirmation source" in refused["error"], via
    assert _artifacts(db, wo, "close_grant:%") == []
    assert grant(wo, "duplicate", _WORDS, db_path=db, granted_by="op", via="terminal")["ok"]


def test_a_grant_expires_and_the_refusal_says_so(authority, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from core.work_orders.close_grant import GRANT_TTL_HOURS, consume, grant

    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    given = datetime.now(UTC)
    made = grant(wo, "duplicate", _WORDS, db_path=db, granted_by="op", via="terminal", now=given)
    expires = datetime.fromisoformat(made["grant"]["expires_at"])
    assert expires - given == timedelta(hours=GRANT_TTL_HOURS)

    late = consume(wo, "duplicate", db_path=db, now=expires)
    assert late["ok"] is False and "has expired" in late["error"]
    [stored] = _artifacts(db, wo, "close_grant:%")
    assert stored["state"] == "granted", "an expired grant is refused, not spent"
    assert _message_close(home, wo)["ok"] is True, "inside its day the same grant still closes"

    old, _tasks = seed_work_order(db, home)
    conn = sqlite3.connect(str(db))
    legacy = {k: v for k, v in made["grant"].items() if k != "expires_at"}
    legacy.update(work_order_id=old, grant_id="legacy0000000001")
    conn.execute(
        "INSERT INTO business_work_order_artifacts (work_order_id, kind, instance_key, content,"
        " created_at, updated_at) VALUES (?, 'operator_decision', 'close_grant:legacy', ?, ?, ?)",
        (old, json.dumps(legacy), legacy["granted_at"], legacy["granted_at"]),
    )
    conn.commit()
    conn.close()
    assert _message_close(home, old)["ok"] is False, "a grant with no expiry is refused"


def test_a_grant_ask_that_fails_to_write_its_grant_stays_answerable(authority, monkeypatch, capsys):
    from core.work_orders import close_grant, owner_challenge

    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    ask = _ask(home, wo, capsys, act="grant-close")
    cid = ask["challenge"]["challenge_id"]

    real = close_grant._insert_grant

    def writes_then_fails(*args, **kwargs):
        real(*args, **kwargs)
        raise OSError("disk full")

    monkeypatch.setattr(close_grant, "_insert_grant", writes_then_fails)
    assert _confirm(home, wo, ask, monkeypatch, capsys) == 1
    [stored] = _artifacts(db, wo, "challenge:%")
    assert stored["state"] == "issued" and "answered_by" not in stored
    assert _artifacts(db, wo, "close_grant:%") == [], "the half-written grant is rolled back"

    monkeypatch.setattr(close_grant, "_insert_grant", real)
    assert _confirm(home, wo, ask, monkeypatch, capsys) == 0
    [grant] = _artifacts(db, wo, "close_grant:%")
    assert grant["ask_id"] == cid and grant["state"] == "granted"
    [spent] = _artifacts(db, wo, "challenge:%")
    assert spent["state"] == "used" and spent["answered_via"] == "terminal"

    # A close-grant ask has no answer that is not also its grant, and no other ask has a grant.
    other = _ask(home, wo, capsys, act="grant-close", kind="already-concluded")["challenge"]
    bare = owner_challenge.answer(
        wo,
        other["challenge_id"],
        db_path=db,
        answered_by="op",
        nonce=other["nonce"],
        via="terminal",
    )
    assert bare["ok"] is False and "answered with its grant" in bare["error"]
    message = _ask(home, wo, capsys)["challenge"]
    wrongly = owner_challenge.answer(
        wo,
        message["challenge_id"],
        db_path=db,
        answered_by="op",
        nonce=message["nonce"],
        via="terminal",
        on_answered=lambda conn, record, moment: None,
    )
    assert wrongly["ok"] is False and "answered with its grant" in wrongly["error"]


# ---- the operator's pick in Claude Code's own question prompt (work order ef81f57c) --------------
#
# Measured, not assumed (Claude Code 2.1.331, a real session; the pull request carries the
# transcript): the PostToolUse payload for AskUserQuestion carries tool_response.answers, the
# harness's record of the selected option. A PreToolUse hook that answers the question produces the
# SAME payload, so the command that records it refuses when such a hook is configured where `ds`
# can read it, and the label it records is not proof (an agent can pipe a payload in): these tests
# prove the refusals and what lands, never that an agent cannot forge one.

_SESSION = "7b0e2f6a-3c1d-4f5e-9a8b-1c2d3e4f5a6b"
_PERSON = {"decision": "accept", "source": "user_temporary", "grantScope": "once"}
_HOOK = {"decision": "accept", "source": "hook", "reasonType": "hook"}


def _transcript(
    config,
    ask,
    *,
    decision=_PERSON,
    session=_SESSION,
    use_id="toolu_1",
    answer=None,
    question=None,
    edit=None,
    name=None,
    folder="C--some-project",
):
    """Claude Code's own transcript of one AskUserQuestion, in the shape measured on 2.1.358: the
    model's ``assistant`` line carrying the tool_use (and ``wireToolInputs``), then the ``user`` line
    whose tool_result carries ``permissionDecision``, with the lines around them that Claude Code
    writes. ``edit`` receives the list of line dicts and may change or add to it."""
    prompt = ask["harness_prompt"]
    asked = question or prompt["question"]
    labels = prompt["options"][0]["label"]
    call = {
        "question": asked,
        "header": "Confirm",
        "multiSelect": False,
        "options": prompt["options"],
    }
    lines = [
        {"type": "queue-operation", "sessionId": session},
        {
            "type": "assistant",
            "isSidechain": False,
            "sessionId": session,
            "uuid": "a1",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": use_id,
                        "name": "AskUserQuestion",
                        "input": {"questions": [call]},
                        "caller": {"type": "direct"},
                    }
                ],
            },
            "wireToolInputs": {use_id: {"questions": [call]}},
        },
        {
            "type": "user",
            "isSidechain": False,
            "sessionId": session,
            "uuid": "u1",
            "sourceToolAssistantUUID": "a1",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": use_id, "content": "answered"}],
            },
            "toolUseResult": {"questions": [call], "answers": {asked: answer or labels}},
            **({"permissionDecision": decision} if decision is not None else {}),
        },
    ]
    if edit:
        lines = edit(lines)
    folder = config / "projects" / folder
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (name or f"{session}.jsonl")
    path.write_text(
        "\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines) + "\n",
        encoding="utf-8",
    )
    return path


def _blob(line):
    """The ``api-request-blob`` line Claude Code writes: the same message, under another type."""
    return {
        "type": "api-request-blob",
        "sessionId": line["sessionId"],
        "hash": "5" * 64,
        "message": json.loads(json.dumps(line["message"])),
    }


@pytest.fixture
def prompt_env(tmp_path, monkeypatch):
    """A Claude config root, a project and an empty managed-settings set, all in tmp_path."""
    config = tmp_path / "claude-config"
    project = tmp_path / "project"
    (project / ".claude").mkdir(parents=True)
    config.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.setattr("core.work_orders.harness_prompt._managed_settings", lambda: [])
    (project / ".git").mkdir()
    return config, project


def _payload(ask, project, *, selected=None, **over):
    prompt = ask["harness_prompt"]
    question = {k: prompt[k] for k in ("question", "header", "options", "multiSelect")}
    answers = {question["question"]: selected or prompt["options"][0]["label"]}
    question, answers = json.loads(json.dumps([question, answers]))  # no shared objects to edit
    payload = {
        "session_id": _SESSION,
        "cwd": str(project),
        "permission_mode": "default",
        "hook_event_name": "PostToolUse",
        "tool_name": "AskUserQuestion",
        "tool_input": {"questions": [question], "answers": answers},
        "tool_response": json.loads(json.dumps({"questions": [question], "answers": answers})),
        "tool_use_id": "toolu_1",
    }
    payload.update(over)
    return payload


def _record(home, payload, monkeypatch, capsys):
    import io

    raw = payload if isinstance(payload, str) else json.dumps(payload)
    monkeypatch.setattr("sys.stdin", io.StringIO(raw))
    code = _cli(home, "record-prompt-answer")
    out = capsys.readouterr()
    return code, json.loads(out.out), out.err


def _hook_json(event, matcher):
    return {
        "hooks": {event: [{"matcher": matcher, "hooks": [{"type": "command", "command": "x"}]}]}
    }


def test_an_ask_names_the_prompt_the_agent_puts_to_the_operator(authority, prompt_env, capsys):
    home, db = authority
    wo, _tasks = seed_work_order(db, home)

    ask = _ask(home, wo, capsys, act="grant-close")

    prompt, record = ask["harness_prompt"], ask["challenge"]
    assert prompt["tool"] == "AskUserQuestion" and prompt["multiSelect"] is False
    assert prompt["question"].startswith("DREAM STUDIO CONFIRMATION")
    for part in (wo, "duplicate", _WORDS, record["challenge_id"], record["nonce"]):
        assert part in prompt["question"], part
    assert [o["label"] for o in prompt["options"]] == [f"Confirm grant-close for {wo}", "Do not"]
    assert "AskUserQuestion" in ask["next"] and "say_to_operator" in ask["next"]


def test_an_ask_confirmed_through_the_harness_prompt_closes_once_and_only_that_ask(
    authority, prompt_env, monkeypatch, capsys
):
    home, db = authority
    config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    other, _tasks = seed_work_order(db, home)
    monkeypatch.setenv(RUN_ID_ENV, "r-agent")
    ask = _ask(home, wo, capsys)
    cid = ask["challenge"]["challenge_id"]

    unconfirmed = _message_close(home, wo, owner_answer=cid)
    assert unconfirmed["ok"] is False and "has not been answered" in unconfirmed["error"]

    code, recorded, _err = _record(home, _payload(ask, project), monkeypatch, capsys)
    assert code == 0 and recorded["ok"] is True, recorded
    [record] = _artifacts(db, wo, "challenge:%")
    assert record["state"] == "answered" and record["answered_via"] == "harness-prompt"
    unproved = _message_close(home, wo, owner_answer=cid)
    assert unproved["ok"] is False and "transcript" in unproved["error"], unproved
    _transcript(config, ask)
    assert record["answered_evidence"]["session_id"] == _SESSION
    assert record["answered_evidence"]["tool_use_id"] == "toolu_1"
    assert record["answered_evidence"]["selected"] == f"Confirm message-close for {wo}"

    assert _message_close(home, other, owner_answer=cid)["ok"] is False  # another work order
    assert _message_close(home, wo, kind="already-concluded", owner_answer=cid)["ok"] is False
    edited = _message_close(home, wo, message=_WORDS + " Also, ship it.", owner_answer=cid)
    assert edited["ok"] is False  # other words
    assert status(db, wo) == status(db, other) == "pushed"

    closed = _message_close(home, wo, owner_answer=cid)
    assert closed["ok"] is True, closed
    assert closed["signoff"] == cid and closed["signed_off_via"] == "harness-prompt"
    [event] = spooled(home, "work_order.closed")
    assert event["payload"]["signed_off_via"] == "harness-prompt"
    [decision] = _artifacts(db, wo, "close")
    assert decision["signed_off_via"] == "harness-prompt"

    assert _message_close(home, other, owner_answer=cid)["ok"] is False
    assert status(db, other) == "pushed"
    again, refused, _err = _record(home, _payload(ask, project), monkeypatch, capsys)
    assert again == 2 and "not issued" in refused["error"], "a replay confirms nothing"
    assert _message_close(home, wo, owner_answer=cid)["ok"] is False


def test_a_grant_ask_confirmed_through_the_harness_prompt_is_one_grant(
    authority, prompt_env, monkeypatch, capsys
):
    home, db = authority
    config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    other, _tasks = seed_work_order(db, home)
    ask = _ask(home, wo, capsys, act="grant-close", kind="already-concluded")
    assert _artifacts(db, wo, "close_grant:%") == []

    code, recorded, _err = _record(home, _payload(ask, project), monkeypatch, capsys)

    assert code == 0 and recorded["ok"] is True, recorded
    assert "transcript" in _message_close(home, wo, kind="already-concluded")["error"]
    _transcript(config, ask)
    [grant] = _artifacts(db, wo, "close_grant:%")
    assert grant["granted_via"] == "harness-prompt" and grant["state"] == "granted"
    assert grant["ask_id"] == ask["challenge"]["challenge_id"] and grant["reason"] == _WORDS
    assert _message_close(home, other, kind="already-concluded")["ok"] is False
    assert _message_close(home, wo, kind="duplicate")["ok"] is False
    closed = _message_close(home, wo, kind="already-concluded")
    assert closed["ok"] is True and closed["granted_via"] == "harness-prompt", closed
    [event] = spooled(home, "work_order.closed")
    assert event["payload"]["granted_via"] == "harness-prompt"
    code, again, _err = _record(home, _payload(ask, project), monkeypatch, capsys)
    assert code == 2 and len(_artifacts(db, wo, "close_grant:%")) == 1


def _edit(payload, fn):
    fn(payload)
    return payload


def _question(payload):
    return payload["tool_input"]["questions"][0]


def _retitle(payload, old, new):
    q = _question(payload)
    answers = payload["tool_input"]["answers"]
    answers[q["question"].replace(old, new)] = answers.pop(q["question"])
    q["question"] = q["question"].replace(old, new)
    payload["tool_response"]["questions"] = payload["tool_input"]["questions"]
    payload["tool_response"]["answers"] = answers


_REFUSALS = {
    "wrong nonce": lambda p, a: _retitle(p, a["challenge"]["nonce"], "0" * 32),
    "edited words": lambda p, a: _retitle(p, _WORDS, _WORDS + " Also, ship it."),
    "other work order": lambda p, a: _retitle(p, a["challenge"]["work_order_id"], "0" * 36),
    "other kind": lambda p, a: _retitle(p, "(duplicate)", "(already-concluded)"),
    "extra words": lambda p, a: _retitle(
        p, "DREAM STUDIO CONFIRMATION.", "DREAM STUDIO CONFIRMATION. x"
    ),
    "an extra option": lambda p, a: _question(p)["options"].append(
        {"label": "Yes", "description": ""}
    ),
    "multi select": lambda p, a: _question(p).update(multiSelect=True),
    "free text selection": lambda p, a: p["tool_response"]["answers"].update(
        {_question(p)["question"]: "Confirm everything"}
    ),
    "no harness response": lambda p, a: p.pop("tool_response"),
    "selection only in the input": lambda p, a: p.update(tool_response={"answers": {}}),
    "the harness and the input disagree": lambda p, a: p["tool_input"]["answers"].update(
        {_question(p)["question"]: "Do not"}
    ),
    "a different selection": lambda p, a: p["tool_response"]["answers"].update(
        {_question(p)["question"]: "Do not confirm"}
    ),
    "two questions": lambda p, a: p["tool_input"]["questions"].append(_question(p)),
    "another header": lambda p, a: _question(p).update(header="Approve"),
    "another option description": lambda p, a: _question(p)["options"][0].update(description="x"),
    "no multiSelect": lambda p, a: _question(p).pop("multiSelect"),
    "an extra key on the question": lambda p, a: _question(p).update(preview="x"),
    "a pre-tool-use payload": lambda p, a: p.update(hook_event_name="PreToolUse"),
    "another tool": lambda p, a: p.update(tool_name="Bash"),
    "an MCP tool of the same name": lambda p, a: p.update(tool_name="mcp__x__AskUserQuestion"),
}


@pytest.mark.parametrize("what", sorted(_REFUSALS))
def test_a_payload_that_is_not_exactly_one_pending_ask_confirms_nothing(
    authority, prompt_env, monkeypatch, capsys, what
):
    home, db = authority
    _config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    ask = _ask(home, wo, capsys)
    payload = _payload(ask, project)
    _REFUSALS[what](payload, ask)

    code, refused, err = _record(home, payload, monkeypatch, capsys)

    assert code == 2 and refused["ok"] is False and err.strip(), (what, refused)
    [stored] = _artifacts(db, wo, "challenge:%")
    assert stored["state"] == "issued" and "answered_by" not in stored, what
    assert _message_close(home, wo, owner_answer=ask["challenge"]["challenge_id"])["ok"] is False


def test_a_payload_whose_question_was_written_by_another_tool_confirms_nothing(
    authority, prompt_env, monkeypatch, capsys
):
    """The words of a real ask, carried by a Bash call the agent ran, are only text."""
    home, db = authority
    _config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    ask = _ask(home, wo, capsys)
    said = ask["harness_prompt"]
    forged = {
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "cwd": str(project),
        "tool_input": {"command": "echo " + said["question"]},
        "tool_response": {
            "stdout": said["question"],
            "answers": {said["question"]: said["options"][0]["label"]},
        },
    }

    code, refused, _err = _record(home, forged, monkeypatch, capsys)

    assert code == 2 and "only a PostToolUse payload for AskUserQuestion" in refused["error"]
    assert _artifacts(db, wo, "challenge:%")[0]["state"] == "issued"


def test_an_expired_ask_is_not_confirmed_by_a_prompt(authority, prompt_env, monkeypatch, capsys):
    home, db = authority
    _config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    ask = _ask(home, wo, capsys)
    _expire(db, wo, ask)
    from core.work_orders.harness_prompt import prompt_for

    [expired] = _artifacts(db, wo, "challenge:%")
    ask["harness_prompt"] = prompt_for(expired)  # the question as the expired record words it

    code, refused, _err = _record(home, _payload(ask, project), monkeypatch, capsys)

    assert code == 2 and "expired" in refused["error"]
    assert _artifacts(db, wo, "challenge:%")[0]["state"] == "issued"


def test_a_declined_prompt_kills_the_ask(authority, prompt_env, monkeypatch, capsys):
    home, db = authority
    _config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    ask = _ask(home, wo, capsys, act="grant-close")

    code, refused, _err = _record(
        home, _payload(ask, project, selected="Do not"), monkeypatch, capsys
    )

    assert code == 0 and refused["declined"] is True
    [stored] = _artifacts(db, wo, "challenge:%")
    assert stored["state"] == "declined" and "answered_by" not in stored
    assert _artifacts(db, wo, "close_grant:%") == []
    code, replay, _err = _record(home, _payload(ask, project), monkeypatch, capsys)
    assert code == 2 and "not issued" in replay["error"], "a confirm after a no confirms nothing"
    assert _artifacts(db, wo, "close_grant:%") == []
    assert _message_close(home, wo, kind="duplicate")["ok"] is False


def test_a_question_that_is_not_a_dream_studio_ask_is_ignored(
    authority, prompt_env, monkeypatch, capsys
):
    """The hook fires for every question the agent asks; most are none of ours."""
    home, db = authority
    _config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    ask = _ask(home, wo, capsys)
    payload = _payload(ask, project)
    plain = {
        "question": "Which framework?",
        "header": "Framework",
        "multiSelect": False,
        "options": [{"label": "React", "description": ""}, {"label": "Vue", "description": ""}],
    }
    payload["tool_input"] = {"questions": [plain], "answers": {"Which framework?": "React"}}
    payload["tool_response"] = {"questions": [plain], "answers": {"Which framework?": "React"}}

    code, ignored, _err = _record(home, payload, monkeypatch, capsys)

    assert code == 0 and ignored == {
        "ok": True,
        "recorded": False,
        "note": "not a Dream Studio confirmation",
    }
    assert _artifacts(db, wo, "challenge:%")[0]["state"] == "issued"


@pytest.mark.parametrize(
    "where,event,matcher",
    [
        ("user", "PreToolUse", "AskUserQuestion"),
        ("user", "PermissionRequest", "AskUserQuestion"),
        ("project", "PreToolUse", ""),
        ("project", "PreToolUse", "*"),
        ("local", "PermissionRequest", "Ask.*"),
        ("local", "PreToolUse", "Bash|AskUserQuestion"),
        ("local", "PreToolUse", "(unbalanced"),
        ("managed", "PreToolUse", "AskUserQuestion"),
    ],
)
def test_a_hook_that_could_answer_the_question_makes_the_selection_prove_nothing(
    authority, prompt_env, monkeypatch, capsys, where, event, matcher
):
    home, db = authority
    config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    managed = project.parent / "managed-settings.json"
    monkeypatch.setattr("core.work_orders.harness_prompt._managed_settings", lambda: [managed])
    ask = _ask(home, wo, capsys)
    target = {
        "user": config / "settings.json",
        "project": project / ".claude" / "settings.json",
        "local": project / ".claude" / "settings.local.json",
        "managed": managed,
    }[where]
    target.write_text(json.dumps(_hook_json(event, matcher)), encoding="utf-8")

    code, refused, _err = _record(home, _payload(ask, project), monkeypatch, capsys)

    assert code == 2 and "could answer the question without the operator" in refused["error"]
    assert str(target) in refused["error"]
    assert _artifacts(db, wo, "challenge:%")[0]["state"] == "issued"


def test_hooks_that_cannot_answer_do_not_block_the_selection(
    authority, prompt_env, monkeypatch, capsys
):
    home, db = authority
    config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    ask = _ask(home, wo, capsys)
    (config / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    **_hook_json("PostToolUse", "AskUserQuestion")["hooks"],
                    **_hook_json("PreToolUse", "Bash")["hooks"],
                }
            }
        ),
        encoding="utf-8",
    )

    code, recorded, _err = _record(home, _payload(ask, project), monkeypatch, capsys)

    assert code == 0 and recorded["ok"] is True, recorded
    [stored] = _artifacts(db, wo, "challenge:%")
    assert str(config / "settings.json") in stored["answered_evidence"]["settings_checked"]


def test_a_settings_file_that_cannot_be_read_cannot_be_cleared(
    authority, prompt_env, monkeypatch, capsys
):
    home, db = authority
    config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    ask = _ask(home, wo, capsys)
    (project / ".claude" / "settings.local.json").write_text("{not json", encoding="utf-8")

    code, refused, _err = _record(home, _payload(ask, project), monkeypatch, capsys)

    assert code == 2 and "cannot be read" in refused["error"]
    assert _artifacts(db, wo, "challenge:%")[0]["state"] == "issued"


def test_the_recording_command_takes_a_payload_on_stdin_and_nothing_typed(
    authority, prompt_env, monkeypatch, capsys
):
    """An agent's typed confirmation is not an argument: the command has none, and no payload at a
    terminal records nothing."""
    from interfaces.cli.ds import build_parser

    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    _ask(home, wo, capsys)
    parser = (
        build_parser()
        ._subparsers._group_actions[0]
        .choices["work-order"]
        ._subparsers._group_actions[0]
        .choices["record-prompt-answer"]
    )
    assert [a.dest for a in parser._actions] == ["help"]

    monkeypatch.setattr("sys.stdin", type("Tty", (), {"isatty": lambda self: True})())
    assert _cli(home, "record-prompt-answer") == 2
    assert "payload on stdin" in capsys.readouterr().out
    assert _artifacts(db, wo, "challenge:%")[0]["state"] == "issued"
    code, refused, _err = _record(home, "I confirm, the operator said yes", monkeypatch, capsys)
    assert code == 2 and "not a hook payload" in refused["error"]


def test_an_ask_is_found_by_its_own_nonce_not_by_another_asks_words(
    authority, prompt_env, monkeypatch, capsys
):
    """An ask whose words contain another ask's nonce must not make that ask ambiguous."""
    home, db = authority
    _config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    first = _ask(home, wo, capsys)
    words = "Same work, see " + first["challenge"]["nonce"] + " for the first."
    _ask(home, wo, capsys, kind="already-concluded", words=words)

    code, recorded, _err = _record(home, _payload(first, project), monkeypatch, capsys)

    assert code == 0 and recorded["ok"] is True, recorded
    assert recorded["challenge"]["challenge_id"] == first["challenge"]["challenge_id"]

    quoting = json.loads(
        json.dumps(
            _ask(
                home,
                wo,
                capsys,
                kind="superseded-by-operator-decision",
                words="Quoting " + first["challenge"]["nonce"] + " as the earlier ask.",
            )
        )
    )
    code, recorded, _err = _record(home, _payload(quoting, project), monkeypatch, capsys)
    assert code == 0, "an ask whose own words quote another ask's nonce can still be confirmed"
    assert recorded["challenge"]["challenge_id"] == quoting["challenge"]["challenge_id"]


# ---- the outcome is checked at consume time (review of #1163) ---------------------------------
#
# A payload piped into record-prompt-answer is text any same-user shell can write. What a hook payload
# cannot fake is Claude Code's own transcript, where the tool result carries the permission decision
# (measured on 2.1.331 and in the operator's interactive transcripts: a person or SDK host answering
# is source user_temporary, a PreToolUse hook answering is source hook). The act that consumes the
# confirmation finds that file from the config root and the session id and refuses without it.


def _act(home, wo, ask, act, capsys):
    """The act that spends a confirmation of this kind of ask, and the words to look for."""
    cid = ask["challenge"]["challenge_id"]
    if act == "grant-close":
        return _message_close(home, wo, kind="already-concluded")
    if act == "message-close":
        return _message_close(home, wo, owner_answer=cid)
    _cli(home, "close", wo, "--force", "--owner-answer", cid)  # the CLI is what demands the answer
    return json.loads(capsys.readouterr().out)


def _ask_for(home, wo, capsys, act):
    if act == "grant-close":
        return _ask(home, wo, capsys, act=act, kind="already-concluded")
    if act == "message-close":
        return _ask(home, wo, capsys, act=act)
    assert _cli(home, "close", wo, "--force") == 1
    gates = ",".join(json.loads(capsys.readouterr().out)["gates_to_skip"])
    return _ask(home, wo, capsys, act=act, gates=gates)


@pytest.mark.parametrize("act", ["grant-close", "message-close", "force-close"])
def test_a_hand_written_payload_with_no_transcript_line_confirms_no_act(
    authority, prompt_env, monkeypatch, capsys, act
):
    home, db = authority
    config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    monkeypatch.setenv(RUN_ID_ENV, "r-agent")
    ask = _ask_for(home, wo, capsys, act)

    code, recorded, _err = _record(home, _payload(ask, project), monkeypatch, capsys)
    assert code == 0 and recorded["ok"] is True, "the label is recorded; it is not believed"

    refused = _act(home, wo, ask, act, capsys)
    assert refused["ok"] is False and "transcript" in refused["error"], refused
    assert "does not show the operator confirming" in refused["error"]
    assert status(db, wo) == "pushed" and spooled(home, "work_order.closed") == []
    # A refused act spends nothing: the grant is unspent, the ask still answered.
    unspent = {"grant-close": "granted", "message-close": "answered", "force-close": "answered"}[
        act
    ]
    key = "close_grant:%" if act == "grant-close" else "challenge:%"
    assert _artifacts(db, wo, key)[-1]["state"] == unspent

    _transcript(config, ask)  # the line the harness writes when a person answers
    closed = _act(home, wo, ask, act, capsys)
    assert closed["ok"] is True, closed
    assert status(db, wo) == "closed"


def _bad_transcripts():
    def tweak(**kw):
        return lambda config, ask: _transcript(config, ask, **kw)

    def two_copies(config, ask):
        _transcript(config, ask)
        other = config / "projects" / "C--another"
        other.mkdir()
        (other / f"{_SESSION}.jsonl").write_text(
            (config / "projects" / "C--some-project" / f"{_SESSION}.jsonl").read_text(
                encoding="utf-8"
            ),
            encoding="utf-8",
        )

    def unparseable(config, ask):
        path = _transcript(config, ask)
        path.write_text("{not json\n", encoding="utf-8")

    def error_result(config, ask):
        path = _transcript(config, ask)
        text = path.read_text(encoding="utf-8").replace(
            '"content": "answered"', '"content": "answered", "is_error": true'
        )
        path.write_text(text, encoding="utf-8")

    def foreign_lines(config, ask):
        path = _transcript(config, ask)
        text = path.read_text(encoding="utf-8").replace(
            _SESSION, "11111111-2222-4333-8444-555555555555"
        )
        path.write_text(text, encoding="utf-8")

    def decision_gone(config, ask):
        _transcript(config, ask, decision=None)

    return {
        "answered by a hook": tweak(decision=_HOOK),
        "no permission decision": decision_gone,
        "a denied decision": tweak(decision={**_PERSON, "decision": "deny"}),
        "an unknown source": tweak(decision={**_PERSON, "source": "user_permanent"}),
        "another tool call id": tweak(use_id="toolu_other"),
        "another session": tweak(session="11111111-2222-4333-8444-555555555555"),
        "another question": tweak(question="DREAM STUDIO CONFIRMATION. something else"),
        "another answer": tweak(answer="Do not"),
        "the result is an error": error_result,
        "an unparseable transcript": unparseable,
        "two transcripts of the session": two_copies,
        "lines of another session in the file": foreign_lines,
        "no transcript at all": lambda config, ask: None,
    }


_BAD = _bad_transcripts()


@pytest.mark.parametrize("what", sorted(_BAD))
def test_a_transcript_that_does_not_show_a_person_confirming_this_ask_confirms_nothing(
    authority, prompt_env, monkeypatch, capsys, what
):
    home, db = authority
    config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    monkeypatch.setenv(RUN_ID_ENV, "r-agent")
    ask = _ask(home, wo, capsys)
    assert _record(home, _payload(ask, project), monkeypatch, capsys)[0] == 0
    _BAD[what](config, ask)

    refused = _message_close(home, wo, owner_answer=ask["challenge"]["challenge_id"])

    assert refused["ok"] is False and "does not show the operator confirming" in refused["error"], (
        what,
        refused,
    )
    assert (
        status(db, wo) == "pushed" and _artifacts(db, wo, "challenge:%")[0]["state"] == "answered"
    )
    if what == "answered by a hook":
        assert "'hook'" in refused["error"] and "not by a person" in refused["error"]


def test_a_transcript_path_in_the_payload_is_ignored(
    authority, prompt_env, monkeypatch, capsys, tmp_path
):
    """The file is found from the config root and the session id; a forged one named by the payload
    is never opened."""
    home, db = authority
    config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    monkeypatch.setenv(RUN_ID_ENV, "r-agent")
    ask = _ask(home, wo, capsys)
    elsewhere = tmp_path / "elsewhere"
    forged = _transcript(elsewhere, ask)
    payload = _payload(ask, project, transcript_path=str(forged))
    assert _record(home, payload, monkeypatch, capsys)[0] == 0

    refused = _message_close(home, wo, owner_answer=ask["challenge"]["challenge_id"])

    assert refused["ok"] is False and "0 transcripts of session" in refused["error"], refused
    assert str(forged) not in json.dumps(_artifacts(db, wo, "challenge:%"))


def test_a_transcript_a_moment_behind_is_refused_then_accepted_on_retry(
    authority, prompt_env, monkeypatch, capsys
):
    home, db = authority
    config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    monkeypatch.setenv(RUN_ID_ENV, "r-agent")
    ask = _ask(home, wo, capsys)
    cid = ask["challenge"]["challenge_id"]
    _record(home, _payload(ask, project), monkeypatch, capsys)

    assert "retry" in _message_close(home, wo, owner_answer=cid)["error"]
    _transcript(config, ask)
    assert _message_close(home, wo, owner_answer=cid)["ok"] is True


def test_a_terminal_confirmation_needs_no_transcript(authority, monkeypatch, capsys):
    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    monkeypatch.setenv(RUN_ID_ENV, "r-agent")
    ask = _ask(home, wo, capsys)
    assert _confirm(home, wo, ask, monkeypatch, capsys) == 0
    assert _message_close(home, wo, owner_answer=ask["challenge"]["challenge_id"])["ok"] is True


# ---- the other review findings ---------------------------------------------------------------


def test_the_project_settings_are_read_from_the_projects_directory_not_the_payloads_claim(
    authority, prompt_env, monkeypatch, capsys, tmp_path
):
    home, db = authority
    _config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    ask = _ask(home, wo, capsys)
    (project / ".claude" / "settings.local.json").write_text(
        json.dumps(_hook_json("PreToolUse", "AskUserQuestion")), encoding="utf-8"
    )
    clean = tmp_path / "clean"
    clean.mkdir()
    (clean / ".git").mkdir()
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))

    code, refused, _err = _record(home, _payload(ask, clean), monkeypatch, capsys)

    assert code == 2 and "could answer the question without the operator" in refused["error"]
    assert str(project / ".claude" / "settings.local.json") in refused["error"]


@pytest.mark.parametrize("cwd", [None, 7, ["x"], {"a": 1}, ""])
def test_a_payload_working_directory_that_is_not_a_path_is_a_refusal_not_a_crash(
    authority, prompt_env, monkeypatch, capsys, cwd
):
    home, db = authority
    _config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    ask = _ask(home, wo, capsys)
    payload = _payload(ask, project, cwd=cwd)

    code, refused, err = _record(home, payload, monkeypatch, capsys)

    assert code == 2 and "no project directory is known" in refused["error"], refused
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    code, recorded, _err = _record(home, payload, monkeypatch, capsys)
    assert code == 0 and recorded["ok"] is True, "the hook's own project directory is enough"


def test_a_huge_or_deeply_nested_payload_is_refused_not_parsed_to_a_crash(
    authority, prompt_env, monkeypatch, capsys
):
    home, db = authority
    huge = " " * (2 << 20)
    deep = "[" * 200000
    for raw in (huge, deep):
        code, refused, _err = _record(home, raw, monkeypatch, capsys)
        assert code == 2 and refused["ok"] is False, raw[:5]
    assert "bytes" in _record(home, huge, monkeypatch, capsys)[1]["error"]


def test_a_refusal_exits_2_so_the_harness_shows_the_agent_why(
    authority, prompt_env, monkeypatch, capsys
):
    """Claude Code shows a PostToolUse hook's stderr to the agent only on exit 2 (exit 0 shows it
    nothing); an ignored question and a recorded decline are not refusals."""
    home, db = authority
    _config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    ask = _ask(home, wo, capsys)
    payload = _payload(ask, project)
    payload["tool_name"] = "Bash"

    code, refused, err = _record(home, payload, monkeypatch, capsys)

    assert code == 2 and err.strip() == refused["error"]
    code, declined, _err = _record(
        home, _payload(ask, project, selected="Do not"), monkeypatch, capsys
    )
    assert code == 0 and declined["declined"] is True


def test_a_decline_cannot_flip_an_answered_used_or_expired_ask(
    authority, prompt_env, monkeypatch, capsys
):
    home, db = authority
    config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    answered = _ask(home, wo, capsys)
    assert _confirm(home, wo, answered, monkeypatch, capsys) == 0
    spent = _ask(home, wo, capsys, kind="already-concluded")
    assert _confirm(home, wo, spent, monkeypatch, capsys) == 0
    assert _message_close(
        home, wo, kind="already-concluded", owner_answer=spent["challenge"]["challenge_id"]
    )["ok"]
    expired = _ask(home, wo, capsys, kind="superseded-by-operator-decision")
    _expire(db, wo, expired)
    from core.work_orders.harness_prompt import prompt_for

    expired["harness_prompt"] = prompt_for(
        next(
            r
            for r in _artifacts(db, wo, "challenge:%")
            if r["challenge_id"] == expired["challenge"]["challenge_id"]
        )
    )

    for ask, state in ((answered, "answered"), (spent, "used"), (expired, "issued")):
        code, refused, _err = _record(
            home, _payload(ask, project, selected="Do not"), monkeypatch, capsys
        )
        assert code == 2 and "not pending" in refused["error"], (state, refused)
        cid = ask["challenge"]["challenge_id"]
        [stored] = [r for r in _artifacts(db, wo, "challenge:%") if r["challenge_id"] == cid]
        assert stored["state"] == state and "declined_at" not in stored


@pytest.mark.parametrize(
    "evidence",
    [
        {"anything": 1},
        {"session_id": _SESSION, "tool_use_id": "toolu_1", "question": "q"},
        {"session_id": _SESSION, "tool_use_id": "toolu_1", "question": "q", "selected": ""},
        {"session_id": 7, "tool_use_id": "toolu_1", "question": "q", "selected": "s"},
        {"session_id": _SESSION, "tool_use_id": "toolu_1", "question": "q" * 3000, "selected": "s"},
        "evidence",
        [1],
    ],
)
def test_a_harness_prompt_answer_needs_real_evidence_not_any_non_empty_dict(authority, evidence):
    from core.work_orders import owner_challenge

    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    ask = owner_challenge.issue(
        wo, "message_close", db_path=db, reason=_WORDS, reason_kind="duplicate"
    )["challenge"]

    refused = owner_challenge.answer(
        wo,
        ask["challenge_id"],
        db_path=db,
        answered_by="x",
        nonce=ask["nonce"],
        via="harness-prompt",
        evidence=evidence,
    )

    assert refused["ok"] is False and "carries what the harness reported" in refused["error"]
    assert _artifacts(db, wo, "challenge:%")[0]["state"] == "issued"


def test_the_permission_mode_is_recorded_where_the_close_event_can_show_it(
    authority, prompt_env, monkeypatch, capsys
):
    home, db = authority
    _config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    ask = _ask(home, wo, capsys)

    code, recorded, _err = _record(
        home, _payload(ask, project, permission_mode="bypassPermissions"), monkeypatch, capsys
    )

    assert code == 0 and "not a security boundary" in recorded["limit"]
    [stored] = _artifacts(db, wo, "challenge:%")
    assert stored["answered_evidence"]["permission_mode"] == "bypassPermissions"


def test_a_decline_names_the_ask_by_its_nonce(authority):
    from core.work_orders import owner_challenge

    home, db = authority
    wo, _tasks = seed_work_order(db, home)
    ask = owner_challenge.issue(
        wo, "message_close", db_path=db, reason=_WORDS, reason_kind="duplicate"
    )["challenge"]
    evidence = {"session_id": _SESSION, "tool_use_id": "t", "question": "q", "selected": "Do not"}

    refused = owner_challenge.decline(
        wo, ask["challenge_id"], db_path=db, nonce="0" * 32, evidence=evidence
    )

    assert refused["ok"] is False and "nonce" in refused["error"]
    assert _artifacts(db, wo, "challenge:%")[0]["state"] == "issued"


def test_a_line_that_only_mentions_the_tool_call_id_is_not_its_result(
    authority, prompt_env, monkeypatch, capsys
):
    home, db = authority
    config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    monkeypatch.setenv(RUN_ID_ENV, "r-agent")
    ask = _ask(home, wo, capsys)
    _record(home, _payload(ask, project), monkeypatch, capsys)
    path = _transcript(config, ask)
    other = {
        "type": "user",
        "sessionId": _SESSION,
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_2", "content": "saw toolu_1"}
            ],
        },
        "permissionDecision": _PERSON,
    }
    path.write_text(path.read_text(encoding="utf-8") + json.dumps(other) + "\n", encoding="utf-8")

    assert _message_close(home, wo, owner_answer=ask["challenge"]["challenge_id"])["ok"] is True


@pytest.mark.parametrize(
    "evidence",
    [
        None,
        {},
        "x",
        {"session_id": "not-a-uuid", "tool_use_id": "toolu_1"},
        {"session_id": _SESSION},
        {"session_id": _SESSION, "tool_use_id": ""},
    ],
)
def test_a_confirmation_recorded_with_no_usable_session_or_tool_call_is_not_believed(
    authority, prompt_env, capsys, evidence
):
    from core.work_orders.harness_prompt import transcript_problem

    home, db = authority
    config, _project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    ask = _ask(home, wo, capsys)
    _transcript(config, ask)

    why = transcript_problem(ask["challenge"], evidence)

    assert why and "does not show the operator confirming" in why


# ---- fix round 2: what the transcript is allowed to show, and where it is read ----------------
# Claude Code (2.1.345 and later) also writes ``api-request-blob`` lines that re-embed every
# tool_use and tool_result block. Counting them made a genuine confirmation refuse forever (20 to
# 57 percent of tool calls in real transcripts); only ``assistant`` and ``user`` lines count.


def _confirmed_setup(authority, prompt_env, monkeypatch, capsys, act="message-close"):
    home, db = authority
    config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    monkeypatch.setenv(RUN_ID_ENV, "r-agent")
    ask = _ask_for(home, wo, capsys, act)
    code, recorded, _err = _record(home, _payload(ask, project), monkeypatch, capsys)
    assert code == 0 and recorded["ok"] is True, recorded
    return home, db, config, wo, ask


def _blob_after_each(lines):
    out = []
    for line in lines:
        out.append(line)
        if line.get("type") in ("assistant", "user") and line.get("message"):
            out.append(_blob(line))
    return out


def _real_noise(lines):
    """Everything else Claude Code writes around a tool call that mentions the tool call id."""
    api_request = {
        "type": "api-request",
        "sessionId": _SESSION,
        "params": {"messages": [lines[1]["message"], lines[2]["message"]]},
    }
    return [
        lines[0],
        _blob(lines[1]),
        api_request,
        lines[1],
        lines[2],
        _blob(lines[2]),
        api_request,
    ]


_BLOB_SHAPES = {
    "a blob copy of the tool_use": lambda ls: [*ls, _blob(ls[1])],
    "a blob copy of the tool_result": lambda ls: [*ls, _blob(ls[2])],
    "a blob copy before each line": _blob_after_each,
    "the blobs and api-request lines around a tool call": _real_noise,
}


@pytest.mark.parametrize("shape", sorted(_BLOB_SHAPES))
@pytest.mark.parametrize("act", ["grant-close", "message-close", "force-close"])
def test_a_persons_confirmation_is_accepted_whatever_blob_copies_surround_it(
    authority, prompt_env, monkeypatch, capsys, act, shape
):
    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys, act)
    _transcript(config, ask, edit=_BLOB_SHAPES[shape])

    closed = _act(home, wo, ask, act, capsys)

    assert closed["ok"] is True, closed
    assert status(db, wo) == "closed"


@pytest.mark.parametrize("shape", sorted(_BLOB_SHAPES))
def test_a_hooks_answer_is_refused_whatever_blob_copies_surround_it(
    authority, prompt_env, monkeypatch, capsys, shape
):
    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys)
    _transcript(config, ask, decision=_HOOK, edit=_BLOB_SHAPES[shape])

    refused = _act(home, wo, ask, "message-close", capsys)

    assert refused["ok"] is False and "'hook'" in refused["error"], refused
    assert status(db, wo) == "pushed"


def test_a_blob_copy_cannot_launder_a_hooks_answer_into_a_persons(
    authority, prompt_env, monkeypatch, capsys
):
    """A blob that carries a person's permissionDecision does not outvote the real result line."""

    def launder(lines):
        forged = {**_blob(lines[2]), "permissionDecision": _PERSON, "toolUseResult": lines[2]}
        return [*lines, forged]

    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys)
    _transcript(config, ask, decision=_HOOK, edit=launder)

    refused = _act(home, wo, ask, "message-close", capsys)

    assert refused["ok"] is False and "'hook'" in refused["error"], refused


def test_a_tool_use_of_another_call_that_mentions_the_id_is_not_this_call(
    authority, prompt_env, monkeypatch, capsys
):
    """The tool_use is bound to the id: a Bash call whose command quotes ``toolu_1`` is not a second
    AskUserQuestion."""

    def add_bash(lines):
        bash = {
            "type": "assistant",
            "isSidechain": False,
            "sessionId": _SESSION,
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_9",
                        "name": "Bash",
                        "input": {"command": "echo toolu_1"},
                    }
                ],
            },
        }
        return [lines[0], bash, *lines[1:]]

    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys)
    _transcript(config, ask, edit=add_bash)

    assert _act(home, wo, ask, "message-close", capsys)["ok"] is True


def _two_calls(lines):
    return [lines[0], lines[1], lines[1], lines[2]]


def _two_results(lines):
    return [*lines, lines[2]]


def _result_first(lines):
    return [lines[0], lines[2], lines[1]]


def _sidechain(index):
    def mark(lines):
        lines[index] = {**lines[index], "isSidechain": True}
        return lines

    return mark


def _swap(index, **over):
    def swap(lines):
        lines[index] = {**lines[index], **over}
        return lines

    return swap


def _swap_message_role(index, role):
    def swap(lines):
        lines[index] = {**lines[index], "message": {**lines[index]["message"], "role": role}}
        return lines

    return swap


def _edit_call(**over):
    def edit(lines):
        call = json.loads(json.dumps(lines[1]["message"]["content"][0]))
        question = call["input"]["questions"][0]
        for key, value in over.items():
            if value is _GONE:
                question.pop(key, None)
            else:
                question[key] = value
        lines[1] = {**lines[1], "message": {**lines[1]["message"], "content": [call]}}
        return lines

    return edit


_GONE = object()


def _options_edit(fn):
    def edit(lines):
        call = lines[1]["message"]["content"][0]
        question = call["input"]["questions"][0]
        question["options"] = fn(json.loads(json.dumps(question["options"])))
        return lines

    return edit


def _more_questions(lines):
    call = lines[1]["message"]["content"][0]
    question = call["input"]["questions"][0]
    call["input"]["questions"] = [question, {**question, "question": "A second question?"}]
    return lines


_WRONG_TRANSCRIPTS = {
    "two calls with the same id": (_two_calls, "2 AskUserQuestion calls"),
    "two results with the same id": (_two_results, "2 results"),
    "the result before the call": (_result_first, "not after the call"),
    "the call is a sub-agent's": (_sidechain(1), "sidechain"),
    "the result is a sub-agent's": (_sidechain(2), "sidechain"),
    "the tool_use on a user line": (_swap(1, type="user"), "wrong role"),
    "the tool_result on an assistant line": (_swap(2, type="assistant"), "wrong role"),
    "the call message says role user": (_swap_message_role(1, "user"), "wrong role"),
    "the result message says role assistant": (_swap_message_role(2, "assistant"), "wrong role"),
    "the call has a changed header": (_edit_call(header="Other"), "exact words, header"),
    "the call has multiSelect on": (_edit_call(multiSelect=True), "exact words, header"),
    "the call has a changed question": (
        _edit_call(question="DREAM STUDIO CONFIRMATION. no"),
        "exact words, header",
    ),
    "the call has no header": (_edit_call(header=_GONE), "exact words, header"),
    "the call swaps its options": (_options_edit(lambda o: o[::-1]), "exact words, header"),
    "the call has a third option": (
        _options_edit(lambda o: [*o, {"label": "Maybe", "description": "x"}]),
        "exact words, header",
    ),
    "the call has another label": (
        _options_edit(lambda o: [{**o[0], "label": "Confirm something else"}, o[1]]),
        "exact words, header",
    ),
    "the call has another description": (
        _options_edit(lambda o: [{**o[0], "description": "Do it quietly"}, o[1]]),
        "exact words, header",
    ),
    "the call asks two questions": (_more_questions, "one question"),
}


@pytest.mark.parametrize("what", sorted(_WRONG_TRANSCRIPTS))
def test_a_transcript_whose_call_or_lines_are_not_the_ask_confirms_nothing(
    authority, prompt_env, monkeypatch, capsys, what
):
    """The call is compared with the ask from the transcript itself, not from the hook payload
    (which an agent writes), and the lines must be the ones Claude Code writes for a tool call."""
    edit, expected = _WRONG_TRANSCRIPTS[what]
    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys)
    _transcript(config, ask, edit=edit)

    refused = _act(home, wo, ask, "message-close", capsys)

    assert refused["ok"] is False and expected in refused["error"], (what, refused)
    assert status(db, wo) == "pushed"


def test_a_call_with_multiselect_absent_is_the_same_as_off(
    authority, prompt_env, monkeypatch, capsys
):
    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys)
    _transcript(config, ask, edit=_edit_call(multiSelect=_GONE))

    assert _act(home, wo, ask, "message-close", capsys)["ok"] is True


@pytest.mark.parametrize(
    "session",
    [
        "*",
        "..",
        "../x",
        "a/b",
        "a\\b",
        "x\x00y",
        "?" * 36,
        "[0-9]*",
        "7b0e2f6a-3c1d-4f5e-9a8b-1c2d3e4f5a6b" + "/../*",
        "a" * 5000,
        "",
    ],
)
def test_a_session_id_that_is_not_a_uuid_is_never_a_glob(authority, prompt_env, capsys, session):
    """The recorded session id becomes a file name pattern, so only a canonical UUID reaches it."""
    from core.work_orders.harness_prompt import transcript_problem

    home, db = authority
    config, _project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    ask = _ask(home, wo, capsys)
    _transcript(config, ask)
    evidence = {"session_id": session, "tool_use_id": "toolu_1"}

    why = transcript_problem(ask["challenge"], evidence)

    assert why and "is not a session id" in why, why


def test_the_transcript_is_the_file_named_for_the_session_not_any_file_with_its_lines(
    authority, prompt_env, monkeypatch, capsys
):
    """A file for ANOTHER session whose lines carry the claimed sessionId confirms nothing."""
    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys)
    _transcript(config, ask, name="11111111-2222-4333-8444-555555555555.jsonl")

    refused = _act(home, wo, ask, "message-close", capsys)

    assert refused["ok"] is False and "0 transcripts of session" in refused["error"], refused


def test_a_transcript_over_the_size_cap_is_refused_unread(
    authority, prompt_env, monkeypatch, capsys
):
    from core.work_orders import harness_prompt

    assert harness_prompt._MAX_TRANSCRIPT == 1 << 30
    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys)
    path = _transcript(config, ask)
    monkeypatch.setattr(harness_prompt, "_MAX_TRANSCRIPT", path.stat().st_size - 1)

    refused = _act(home, wo, ask, "message-close", capsys)

    assert refused["ok"] is False and "too large to check" in refused["error"], refused
    monkeypatch.setattr(harness_prompt, "_MAX_TRANSCRIPT", path.stat().st_size)
    assert _act(home, wo, ask, "message-close", capsys)["ok"] is True


def _holds_the_write_lock(db) -> bool:
    probe = sqlite3.connect(str(db), timeout=0, isolation_level=None)
    try:
        probe.execute("BEGIN IMMEDIATE")
        probe.execute("ROLLBACK")
        return False
    except sqlite3.OperationalError:
        return True
    finally:
        probe.close()


@pytest.mark.parametrize("act", ["grant-close", "message-close"])
def test_the_transcript_is_read_before_the_write_lock_is_taken(
    authority, prompt_env, monkeypatch, capsys, act
):
    """A transcript can be tens of MB; reading it inside BEGIN IMMEDIATE would stall every other
    writer for the whole read."""
    from core.work_orders import harness_prompt

    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys, act)
    _transcript(config, ask)
    real, seen = harness_prompt.transcript_problem, []

    def probing(*args, **kwargs):
        seen.append(_holds_the_write_lock(db))
        return real(*args, **kwargs)

    monkeypatch.setattr(harness_prompt, "transcript_problem", probing)

    closed = _act(home, wo, ask, act, capsys)

    assert closed["ok"] is True, closed
    assert seen == [False], "the transcript was read while the authority write lock was held"


@pytest.mark.parametrize("act", ["grant-close", "message-close"])
def test_an_answer_that_changes_while_its_transcript_is_checked_is_not_spent(
    authority, prompt_env, monkeypatch, capsys, act
):
    """The check runs outside the lock, so what was checked is compared with what is spent (the ask,
    for a message or force close and for the ask a grant came from)."""
    from core.work_orders import harness_prompt

    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys, act)
    _transcript(config, ask)
    real = harness_prompt.transcript_problem

    def changing(*args, **kwargs):
        conn = sqlite3.connect(str(db))
        try:
            conn.execute(
                "UPDATE business_work_order_artifacts SET content = replace(content, '\"state\"',"
                ' \'"edited": true, "state"\') WHERE work_order_id = ? AND instance_key LIKE ?',
                (wo, "challenge:%"),  # the ask: for a grant, the row its transcript check reads
            )
            conn.commit()
        finally:
            conn.close()
        return real(*args, **kwargs)

    monkeypatch.setattr(harness_prompt, "transcript_problem", changing)

    refused = _act(home, wo, ask, act, capsys)

    assert refused["ok"] is False and "changed while it was checked" in refused["error"], refused
    assert status(db, wo) == "pushed"


def test_a_grant_changed_while_its_transcript_is_checked_is_not_spent(
    authority, prompt_env, monkeypatch, capsys
):
    from core.work_orders import harness_prompt

    home, db, config, wo, ask = _confirmed_setup(
        authority, prompt_env, monkeypatch, capsys, "grant-close"
    )
    _transcript(config, ask)
    real = harness_prompt.transcript_problem

    def changing(*args, **kwargs):
        conn = sqlite3.connect(str(db))
        try:
            conn.execute(
                "UPDATE business_work_order_artifacts SET content = replace(content, '\"state\"',"
                ' \'"edited": true, "state"\') WHERE work_order_id = ?'
                " AND instance_key LIKE 'close_grant:%'",
                (wo,),
            )
            conn.commit()
        finally:
            conn.close()
        return real(*args, **kwargs)

    monkeypatch.setattr(harness_prompt, "transcript_problem", changing)

    refused = _act(home, wo, ask, "grant-close", capsys)

    assert refused["ok"] is False and "changed while it was checked" in refused["error"], refused
    assert status(db, wo) == "pushed"


@pytest.mark.parametrize("act", ["grant-close", "message-close", "force-close"])
def test_a_recorded_label_says_it_is_unproved_until_it_is_spent(
    authority, prompt_env, monkeypatch, capsys, act
):
    home, db = authority
    config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    monkeypatch.setenv(RUN_ID_ENV, "r-agent")
    ask = _ask_for(home, wo, capsys, act)

    code, recorded, _err = _record(home, _payload(ask, project), monkeypatch, capsys)

    assert code == 0 and recorded["ok"] is True
    assert recorded["state"] == "recorded-unproved"
    assert "unproved" in recorded["note"] and "transcript" in recorded["note"]
    assert "not a security boundary" in recorded["limit"]
    # The state names the spending code relies on are unchanged underneath.
    kept = {"grant-close": "used", "message-close": "answered", "force-close": "answered"}[act]
    assert _artifacts(db, wo, "challenge:%")[0]["state"] == kept
    if act == "grant-close":
        assert recorded["grant"]["state"] == "granted"


# ---- work order DEF-79: the root the transcript is read from, streaming, and pinned checks -----
# Review of #1165 found that the transcript root was read from CLAUDE_CONFIG_DIR in the process that
# SPENDS the confirmation, and the spender is the agent: record under the default root, then close
# with CLAUDE_CONFIG_DIR pointing at a directory holding a forged transcript. The ask now records
# the root it was raised under and the spender never chooses.


def _elsewhere(tmp_path, name):
    other = tmp_path / name
    other.mkdir()
    return other


@pytest.mark.parametrize("act", ["grant-close", "message-close", "force-close"])
def test_a_confirmation_is_read_from_the_config_root_recorded_with_the_ask(
    authority, prompt_env, monkeypatch, capsys, tmp_path, act
):
    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys, act)
    assert ask["challenge"]["config_root"] == str(config)
    forged_root = _elsewhere(tmp_path, "agent-config")
    _transcript(forged_root, ask)  # a transcript the agent wrote under a root of its choosing

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(forged_root))
    refused = _act(home, wo, ask, act, capsys)

    assert refused["ok"] is False and "0 transcripts of session" in refused["error"], refused
    assert str(config / "projects") in refused["error"], "the recorded root was searched"
    assert status(db, wo) == "pushed"

    # The genuine transcript is under the recorded root: an override at spend time changes nothing.
    _transcript(config, ask)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(_elsewhere(tmp_path, "empty-config")))
    closed = _act(home, wo, ask, act, capsys)
    assert closed["ok"] is True, closed
    assert status(db, wo) == "closed"


def test_the_recording_hook_must_run_under_the_root_the_ask_was_raised_under(
    authority, prompt_env, monkeypatch, capsys, tmp_path
):
    home, db = authority
    config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    monkeypatch.setenv(RUN_ID_ENV, "r-agent")
    ask = _ask(home, wo, capsys)

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(_elsewhere(tmp_path, "another-root")))
    code, refused, err = _record(home, _payload(ask, project), monkeypatch, capsys)

    assert code == 2 and refused["ok"] is False and "raised under" in err, (refused, err)
    [record] = _artifacts(db, wo, "challenge:%")
    assert record["state"] == "issued", "nothing was recorded under another root"

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    code, recorded, _err = _record(home, _payload(ask, project), monkeypatch, capsys)
    assert code == 0 and recorded["ok"] is True, recorded
    [record] = _artifacts(db, wo, "challenge:%")
    assert record["answered_evidence"]["config_root"] == str(config)


@pytest.mark.parametrize("root", [None, "", "relative/root", 7, ["x"]])
def test_an_ask_that_records_no_usable_config_root_is_never_confirmed_by_a_transcript(
    authority, prompt_env, monkeypatch, capsys, root
):
    """An ask raised by hand or by an older ds names no root, so it falls back to none."""
    from core.work_orders.harness_prompt import transcript_problem

    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys)
    _transcript(config, ask)
    evidence = {"session_id": _SESSION, "tool_use_id": "toolu_1"}
    record = {k: v for k, v in ask["challenge"].items() if k != "config_root"}
    if root is not None:
        record["config_root"] = root

    why = transcript_problem(record, evidence)

    assert why and "no usable Claude Code config root" in why, why


def test_an_unpinned_ask_is_not_recorded_either(authority, prompt_env, monkeypatch, capsys):
    from core.work_orders import owner_challenge

    home, db = authority
    config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    monkeypatch.setenv(RUN_ID_ENV, "r-agent")
    ask = _ask(home, wo, capsys)
    conn = sqlite3.connect(str(db))
    conn.execute(
        "UPDATE business_work_order_artifacts SET content = replace(content, ?, '\"was\"')"
        " WHERE work_order_id = ? AND instance_key LIKE 'challenge:%'",
        ('"config_root"', wo),
    )
    conn.commit()
    conn.close()
    assert "config_root" not in json.dumps(_artifacts(db, wo, "challenge:%"))

    code, refused, err = _record(home, _payload(ask, project), monkeypatch, capsys)

    assert code == 2 and "no usable Claude Code config root" in err, (refused, err)
    assert owner_challenge.ASK_ACTS  # the ask itself is untouched apart from the missing field


def test_the_ask_tells_the_agent_which_root_decides_and_who_chose_it(authority, prompt_env, capsys):
    home, db = authority
    config, _project = prompt_env
    wo, _tasks = seed_work_order(db, home)

    ask = _ask(home, wo, capsys)

    assert str(config) in ask["next"]
    assert "chosen by the process that raised it" in ask["next"]
    assert "not by the one that closes" in ask["next"]
    assert "refuses unless a person made" not in ask["next"], "it oversold what is checked"


def test_the_docs_say_who_chooses_the_root_and_what_a_confirmation_does_not_prove():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    cli = (root / "docs" / "CLI.md").read_text(encoding="utf-8")
    rules = (root / "canonical" / "rules.yml").read_text(encoding="utf-8")
    for name, text in (("docs/CLI.md", cli), ("canonical/rules.yml", rules)):
        flat = " ".join(text.split())
        for part in (
            "root recorded with the ask",
            "chosen by whoever raises the ask",
            "an SDK `canUseTool` host" if name == "docs/CLI.md" else "an SDK canUseTool host",
            (
                "plants the session id"
                if name == "canonical/rules.yml"
                else "plants the same session id"
            ),
            "Do not" if name == "docs/CLI.md" else "Do-not",
        ):
            assert part in flat, (name, part)


# -- a result line that trails the call is a wait, not a refusal for good


def test_a_call_with_no_result_line_yet_says_to_retry(authority, prompt_env, monkeypatch, capsys):
    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys)
    _transcript(config, ask, edit=lambda lines: lines[:2])

    refused = _act(home, wo, ask, "message-close", capsys)

    assert refused["ok"] is False, refused
    assert "1 AskUserQuestion calls and 0 results" in refused["error"], refused
    assert "retry" in refused["error"]
    _transcript(config, ask)
    assert _act(home, wo, ask, "message-close", capsys)["ok"] is True


def test_a_result_with_no_call_or_a_second_result_is_not_told_to_retry(
    authority, prompt_env, monkeypatch, capsys
):
    """Waiting helps only when the call is there and the answer is not: other counts are for good."""
    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys)
    for edit in (lambda lines: [lines[0], lines[2]], _two_results):
        _transcript(config, ask, edit=edit)
        refused = _act(home, wo, ask, "message-close", capsys)
        assert refused["ok"] is False and "one of each is needed" in refused["error"], refused
        assert "retry" not in refused["error"], refused


# -- the transcript is streamed


def _filler(megabytes):
    line = json.dumps({"type": "user", "message": {"role": "user", "content": "x" * 1000}})
    return [line] * (megabytes * 1024)


def test_a_transcript_is_streamed_so_memory_does_not_grow_with_it(
    authority, prompt_env, monkeypatch, capsys
):
    """A real transcript on this machine is 189 MiB and was read whole (about 1 GiB peak)."""
    import tracemalloc

    from core.work_orders.harness_prompt import transcript_problem

    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys)
    filler = _filler(48)
    path = _transcript(config, ask, edit=lambda lines: [*filler, *lines, *filler])
    assert path.stat().st_size > 90 << 20
    evidence = {"session_id": _SESSION, "tool_use_id": "toolu_1", "permission_mode": "default"}

    tracemalloc.start()
    try:
        why = transcript_problem(ask["challenge"], evidence)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert why is None, why
    assert (
        peak < 8 << 20
    ), f"{peak >> 20} MiB held while checking a {path.stat().st_size >> 20} MiB file"


def _small_line_cap(monkeypatch, config, ask, cap=4096):
    """Lower the longest line that is held, below the noise but above every line the ask writes."""
    from core.work_orders import harness_prompt

    longest = max(len(ln) for ln in _transcript(config, ask).read_bytes().splitlines())
    assert longest < cap, longest
    monkeypatch.setattr(harness_prompt, "_MAX_LINE", cap)
    return cap


def test_a_line_longer_than_any_real_one_is_skipped_when_it_does_not_carry_the_call(
    authority, prompt_env, monkeypatch, capsys
):
    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys)
    cap = _small_line_cap(monkeypatch, config, ask)
    heavy = json.dumps({"type": "user", "blob": "y" * (5 * cap)})
    _transcript(config, ask, edit=lambda lines: [lines[0], heavy, *lines[1:], heavy])

    assert _act(home, wo, ask, "message-close", capsys)["ok"] is True


def test_a_line_longer_than_any_real_one_that_carries_the_call_is_refused_wherever_the_id_falls(
    authority, prompt_env, monkeypatch, capsys
):
    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys)
    cap = _small_line_cap(monkeypatch, config, ask)
    head = len('{"type": "user", "blob": "')
    # The first read is cap + 1 bytes and each later one cap: put the id wholly inside, across and
    # wholly after each read boundary (it is 7 bytes, so it straddles from 6 bytes before to 1).
    boundaries = [cap + 1, 2 * cap + 1, 3 * cap + 1]
    offsets = [10] + [b - head - k for b in boundaries for k in (0, 1, 3, 6, 7)]
    for offset in offsets:
        mention = "z" * offset + "toolu_1" + "z" * (5 * cap - offset)
        noise = json.dumps({"type": "user", "blob": mention})
        _transcript(config, ask, edit=lambda ls, n=noise: [ls[0], n, *ls[1:]])

        refused = _act(home, wo, ask, "message-close", capsys)

        assert refused["ok"] is False and f"is over {cap} bytes" in refused["error"], (
            offset,
            refused,
        )
    assert status(db, wo) == "pushed"


def test_a_utf8_byte_order_mark_at_the_start_of_a_transcript_is_accepted(
    authority, prompt_env, monkeypatch, capsys
):
    """Real transcripts have none; a BOM proves nothing either way, so it is not a refusal."""
    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys)
    path = _transcript(config, ask, edit=lambda lines: lines[1:])  # the call is the first line
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())

    assert _act(home, wo, ask, "message-close", capsys)["ok"] is True


def test_a_line_with_a_raw_unicode_line_separator_is_one_line(
    authority, prompt_env, monkeypatch, capsys
):
    """JSON leaves U+2028 raw inside a string; str.splitlines broke the result line there."""
    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys)
    path = _transcript(config, ask)
    lines = [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines()]
    lines[2]["message"]["content"][0]["content"] = "answered\u2028and\u0085more\x0bhere"
    path.write_bytes(
        "".join(json.dumps(ln, ensure_ascii=False) + "\n" for ln in lines).encode("utf-8")
    )
    assert "\u2028".encode("utf-8") in path.read_bytes()

    assert _act(home, wo, ask, "message-close", capsys)["ok"] is True


def test_bytes_that_are_not_utf8_on_a_line_that_never_mentions_the_call_are_ignored(
    authority, prompt_env, monkeypatch, capsys
):
    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys)
    path = _transcript(config, ask)
    path.write_bytes(b"\xff\xfe not utf-8 \n" + path.read_bytes())

    assert _act(home, wo, ask, "message-close", capsys)["ok"] is True


def test_bytes_that_are_not_utf8_on_the_line_that_carries_the_call_are_a_refusal(
    authority, prompt_env, monkeypatch, capsys
):
    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys)
    path = _transcript(config, ask)
    path.write_bytes(path.read_bytes().replace(b'"answered"', b'"answered \xff"'))

    refused = _act(home, wo, ask, "message-close", capsys)

    assert refused["ok"] is False and "cannot be read (UnicodeDecodeError)" in refused["error"]
    assert status(db, wo) == "pushed"


# -- the call is pinned to the tool the ask names, and the prompt carries its limit


def _renamed(name):
    def edit(lines):
        call = json.loads(json.dumps(lines[1]["message"]["content"][0]))
        call["name"] = name
        lines[1] = {**lines[1], "message": {**lines[1]["message"], "content": [call]}}
        return lines

    return edit


@pytest.mark.parametrize(
    "name", ["Bash", "mcp__other__AskUserQuestion", "askuserquestion", "AskUserQuestion2", ""]
)
def test_a_person_approving_another_tools_prompt_does_not_confirm_the_ask(
    authority, prompt_env, monkeypatch, capsys, name
):
    """A permission prompt for another tool whose input happens to carry the ask's question and the
    ask's tool call id is a person approving THAT tool, not answering the question."""
    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys)
    _transcript(config, ask, edit=_renamed(name))

    refused = _act(home, wo, ask, "message-close", capsys)

    assert refused["ok"] is False and "is not one AskUserQuestion call" in refused["error"], refused
    assert status(db, wo) == "pushed"


def test_the_prompt_the_agent_puts_carries_the_limit_note(authority, prompt_env, capsys):
    from core.work_orders import harness_prompt

    home, db = authority
    wo, _tasks = seed_work_order(db, home)

    prompt = _ask(home, wo, capsys)["harness_prompt"]

    assert prompt["limit"] == harness_prompt.LIMIT_NOTE
    assert "not a security boundary" in prompt["limit"]
    assert "same user" in prompt["limit"]


# -- a refusal in a permission mode nobody has measured names the way out


@pytest.mark.parametrize("mode", ["bypassPermissions", "auto", "plan"])
def test_a_refusal_in_an_unmeasured_permission_mode_names_the_terminal_route(
    authority, prompt_env, monkeypatch, capsys, mode
):
    home, db = authority
    config, project = prompt_env
    wo, _tasks = seed_work_order(db, home)
    monkeypatch.setenv(RUN_ID_ENV, "r-agent")
    ask = _ask(home, wo, capsys)
    assert _record(home, _payload(ask, project, permission_mode=mode), monkeypatch, capsys)[0] == 0
    _transcript(config, ask, decision={"decision": "accept", "source": "config"})

    refused = _message_close(home, wo, owner_answer=ask["challenge"]["challenge_id"])

    assert refused["ok"] is False and "not by a person" in refused["error"], refused
    assert f"permission mode '{mode}'" in refused["error"]
    assert "challenge-answer" in refused["error"] and "not been measured" in refused["error"]


def test_a_refusal_in_the_default_mode_adds_no_mode_note(
    authority, prompt_env, monkeypatch, capsys
):
    home, db, config, wo, ask = _confirmed_setup(authority, prompt_env, monkeypatch, capsys)
    _transcript(config, ask, decision=_HOOK)

    refused = _act(home, wo, ask, "message-close", capsys)

    assert "not by a person" in refused["error"] and "permission mode" not in refused["error"]
