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
    assert grant(wo, "because", _WORDS, db_path=db, granted_by="op")["ok"] is False
    assert grant(wo, "duplicate", "ok", db_path=db, granted_by="op")["ok"] is False
    assert grant(wo, "duplicate", _WORDS, db_path=db, granted_by="")["ok"] is False
    assert grant("no-such-wo", "duplicate", _WORDS, db_path=db, granted_by="op")["ok"] is False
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
