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
# The operator's yes in a chat reaches the agent as text, and text is what the agent can write. No
# carrier delivers the operator's answer to anything but the model (Claude Code's hooks see a
# permission request, never the choice), so an ask is confirmed the one way that can be proved: the
# operator types at a real terminal. These tests drive the real CLI over a temp home; the terminal
# is the one seam, ``_confirm_challenge``, exactly as for ``grant-close`` above.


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
    for source in ("chat", "harness-prompt", "", "terminal "):
        refused = owner_challenge.answer(
            wo, cid, db_path=db, answered_by="agent", nonce=record["nonce"], via=source
        )
        assert refused["ok"] is False and "confirmation source" in refused["error"], source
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
