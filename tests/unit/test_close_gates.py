"""The `independent_review` close gate: operator attestation, the envelope requirement and
the acceptance-criteria gate, each exercised through the real gate.
"""

from __future__ import annotations

import json
import pathlib

import pytest

from core.work_orders import close_gates
from tests.helpers.odd_home_authority import PROJECT_ID, WORK_ORDER_ID


@pytest.fixture
def gate(monkeypatch, tmp_path):
    """Run the REAL `independent_review` gate over a verdict we supply.

    Only the artifact read is stubbed -- the gate's own logic, including the envelope and
    staleness checks it applies before ours, runs unmodified. A test that reimplemented
    the predicate would pass while the gate did something else, which is the shape this
    module exists to refuse.
    """

    def run(verdict: dict, *, envelope: dict | None = None) -> tuple[bool, str]:
        monkeypatch.setattr(
            close_gates,
            "_artifact_with_envelope",
            lambda *a, **k: (
                json.dumps(verdict),
                envelope if envelope is not None else {"generator": "ds work-order verify"},
            ),
        )
        # Staleness is a separate concern with its own tests; neutralised so a failure
        # here is unambiguously about the attestation.
        monkeypatch.setattr(close_gates, "_provenance_staleness", lambda *a, **k: None)
        return close_gates.run_gate_check(
            "independent_review",
            planning_root=tmp_path,
            work_order_id="wo-under-test",
            project_id="proj",
            conn=None,
            db_path=tmp_path / "studio.db",
        )

    return run


_PASSING = {
    "passed": True,
    "certification_basis": "git_diff",
    "summary": "the work landed",
    "scores": {"composite": 0.9},
}


def test_an_operator_attestation_is_exempt_and_still_closes(gate) -> None:
    """A person certifying work with no machine-traceable evidence needs no machine review.

    There is no diff for a review to be relevant to. Demanding one here would block
    `ds work-order attest` outright -- so the exemption is deliberate, and this test is what stops the gate from silently
    breaking attestation the next time it is tightened.
    """
    ok, reason = gate(
        {
            "passed": True,
            "certification_basis": "operator_attested",
            "attestation": "design-only work, verified by hand",
            "summary": "attested",
        }
    )

    assert ok, f"operator attestation must remain closable: {reason}"


def test_a_FAILED_attestation_is_not_exempt(gate) -> None:
    """The exemption is "a person certified this", not "the basis string says attested".

    The first cut of this gate tested `certification_basis` alone while the sibling gate
    beside it tested basis AND `passed`. Two sites deciding one question, one consulting a
    subset of the other's predicates -- the exact defect. `verdict_is_operator_attested` is
    now the single definition, and this test fails if anyone re-splits it.
    """
    ok, reason = gate(
        {
            "passed": False,
            "certification_basis": "operator_attested",
            "summary": "attestation recorded against work that did not pass",
        }
    )

    assert not ok, "a failed attestation must not inherit the exemption a passing one gets"


def test_the_one_attestation_predicate_is_what_both_gates_read() -> None:
    """Held directly, so re-splitting the predicate fails here and not only by symptom."""
    f = close_gates.verdict_is_operator_attested

    assert f({"passed": True, "certification_basis": "operator_attested"})
    assert not f({"passed": False, "certification_basis": "operator_attested"})
    assert not f({"passed": True, "certification_basis": "git_diff"})
    assert not f({})


# ── The legacy-envelope fallback, entered rather than assumed ──────────────────
#
# `_envelope_absence_is_legacy` decides whether a MISSING provenance envelope is expected
# (the work order predates envelopes) or damning (it is hand-written). It had no test
# mentioning it anywhere, and the untested-fallback gate caught that the moment this module
# was touched -- a fallback runs only when the primary path is unavailable, which is the
# condition nobody develops in, so it is the code most likely to be wrong and least likely
# to be noticed.


class _FakeConn:
    """Answers the one query the helper makes, including by refusing to."""

    def __init__(self, created_at=None, raises=False):
        self._created_at = created_at
        self._raises = raises

    def execute(self, *_args, **_kwargs):
        if self._raises:
            raise RuntimeError("business_work_orders is not in this database")
        row = (self._created_at,) if self._created_at is not None else None

        class _Cursor:
            def fetchone(self_inner):
                return row

        return _Cursor()


def test_a_work_order_from_before_the_cutover_is_allowed_its_missing_envelope() -> None:
    """The fallback's reason for existing: envelopes did not exist yet."""
    assert close_gates._envelope_absence_is_legacy(
        _FakeConn(created_at="2026-08-18T12:00:00+00:00"), "wo-old"
    )


def test_a_work_order_from_after_the_cutover_is_not_excused() -> None:
    """The boundary in the other direction, without which the helper could return True
    unconditionally and every test above would still pass."""
    assert not close_gates._envelope_absence_is_legacy(
        _FakeConn(created_at="2026-08-20T12:00:00+00:00"), "wo-new"
    )


def test_the_cutover_day_itself_is_not_excused() -> None:
    """`<` not `<=`: a work order created ON the cutover day postdates it."""
    assert not close_gates._envelope_absence_is_legacy(
        _FakeConn(created_at=close_gates._PROVENANCE_CUTOVER + "T00:00:00+00:00"), "wo-edge"
    )


def test_an_unreadable_timestamp_fails_open_and_that_is_deliberate() -> None:
    """The branch nobody develops in, entered on purpose.

    Refusing to close a work order because its own timestamp is unreadable would be a
    worse failure than accepting one envelope-less artifact -- and the staleness check
    still applies to everything that DOES carry an envelope. Both unreadable shapes are
    driven: no row at all, and a query that raises.
    """
    assert close_gates._envelope_absence_is_legacy(_FakeConn(created_at=None), "wo-missing")
    assert close_gates._envelope_absence_is_legacy(_FakeConn(raises=True), "wo-no-table")


def test_the_envelope_requirement_consults_the_fallback() -> None:
    """The helper is reached from the gate, not merely defined beside it.

    A fallback with correct logic that nothing calls is the mechanism-with-no-caller
    shape; this drives `_envelope_required`, which is the only reason the helper exists.
    """
    old, new = _FakeConn("2026-08-18T00:00:00+00:00"), _FakeConn("2026-08-20T00:00:00+00:00")

    assert (
        close_gates._envelope_required(old, "wo-old", None, "review-verdict.json", "re-run verify")
        is None
    ), "a pre-cutover work order must not be refused for a missing envelope"

    refusal = close_gates._envelope_required(
        new, "wo-new", None, "review-verdict.json", "re-run verify"
    )
    assert refusal and "provenance envelope" in refusal
    assert "re-run verify" in refusal, "a refusal must carry the remedy it was handed"

    assert (
        close_gates._envelope_required(
            new, "wo-new", {"generator": "ds work-order verify"}, "review-verdict.json", "r"
        )
        is None
    ), "a present envelope short-circuits before the fallback is consulted at all"


# -- WO b273cc92: both gates agree about whose work a carried task is ----------
#
# `_check_tasks_done` exempts a task the carry record moved to another work order, and
# keys on the RECORD rather than on status for a stated reason: excluding
# status='deleted' outright would make deleting a task a way to close a work order with
# its work undone. `_run_ac_gate` read the same rows and ran their criteria anyway.
#
# Measured on WO 17466550: three tasks carried away, all three carry records present,
# `tasks_done` passing, and `executable_ac` failing on all three of their TEST-CHECKs --
# tests nobody wrote, because the work had moved. The close was blocked for work the work
# order no longer owned, with no remedy but --force.


def _ac_gate_failures(monkeypatch, tmp_path, tasks, carried):
    """Run the REAL _run_ac_gate over supplied tasks with a supplied carry record."""
    monkeypatch.setattr(close_gates, "_read_wo_tasks", lambda conn, wid: tasks)
    monkeypatch.setattr(
        "core.work_orders.carry_over.carried_task_ids", lambda wid, *, db_path: carried
    )

    seen = {}

    def _run(task_list, db_path, project_root=None):
        seen["titles"] = [t["title"] for t in task_list]
        return {
            t["title"]: [
                {
                    "kind": "TEST-CHECK",
                    "expr": t["acceptance_criteria"],
                    "passed": False,
                    "detail": "deliberately failing",
                }
            ]
            for t in task_list
            if t.get("acceptance_criteria")
        }

    monkeypatch.setattr("core.work_orders.verify.run_executable_checks", _run)
    monkeypatch.setattr("core.work_orders.verify.resolve_project_root", lambda *a, **k: tmp_path)
    failures = close_gates._run_ac_gate(
        None, work_order_id="wo-under-test", db_path=tmp_path / "studio.db"
    )
    return failures, seen.get("titles", [])


def test_the_ac_gate_skips_a_carried_tasks_criterion(monkeypatch, tmp_path) -> None:
    """A task the carry record moved is not this work order's outstanding work."""
    tasks = [
        {
            "task_id": "kept",
            "title": "still here",
            "description": "",
            "status": "complete",
            "acceptance_criteria": "TEST-CHECK: a::b",
        },
        {
            "task_id": "moved",
            "title": "carried away",
            "description": "",
            "status": "deleted",
            "acceptance_criteria": "TEST-CHECK: gone::missing",
        },
    ]
    _, ran = _ac_gate_failures(monkeypatch, tmp_path, tasks, {"moved"})

    assert "carried away" not in ran, (
        "the AC gate ran a carried task's criterion, blocking the close for work that "
        "now belongs to another work order"
    )
    assert "still here" in ran, "the remaining task's criterion must still run"


def test_an_uncarried_deleted_task_still_blocks_on_its_criterion(monkeypatch, tmp_path) -> None:
    """Deletion must not become the escape hatch.

    This is the line the fix must not cross. `_check_tasks_done` refuses to key on status
    precisely so that deleting a task cannot close a work order with its work undone, and
    this gate now keys on the same record for the same reason. A task deleted with NO
    carry record keeps its criterion and keeps blocking.
    """
    tasks = [
        {
            "task_id": "vanished",
            "title": "deleted without a record",
            "description": "",
            "status": "deleted",
            "acceptance_criteria": "TEST-CHECK: a::b",
        },
    ]
    failures, ran = _ac_gate_failures(monkeypatch, tmp_path, tasks, set())

    assert "deleted without a record" in ran, (
        "a task deleted with no carry record was exempted, which makes `task.deleted` a "
        "way to delete your way to a green close"
    )
    assert failures, "its failing criterion must still surface as a blocker"


def test_an_unreadable_carry_record_exempts_nothing(monkeypatch, tmp_path) -> None:
    """Fail toward running the checks, not toward skipping them.

    If the carry record cannot be read, the safe answer is that nothing was carried --
    which runs every criterion. Failing the other way would silently exempt whatever the
    unreadable record might have named, and an exemption granted by an error is the
    shape this gate exists to refuse.
    """

    def _boom(wid, *, db_path):
        raise RuntimeError("carry record unreadable")

    tasks = [
        {
            "task_id": "t1",
            "title": "a task",
            "description": "",
            "status": "deleted",
            "acceptance_criteria": "TEST-CHECK: a::b",
        },
    ]
    monkeypatch.setattr(close_gates, "_read_wo_tasks", lambda conn, wid: tasks)
    monkeypatch.setattr("core.work_orders.carry_over.carried_task_ids", _boom)

    ran = {}

    def _run(task_list, db_path, project_root=None):
        ran["titles"] = [t["title"] for t in task_list]
        return {}

    monkeypatch.setattr("core.work_orders.verify.run_executable_checks", _run)
    monkeypatch.setattr("core.work_orders.verify.resolve_project_root", lambda *a, **k: tmp_path)
    close_gates._run_ac_gate(None, work_order_id="wo", db_path=tmp_path / "studio.db")

    assert ran.get("titles") == [
        "a task"
    ], "an unreadable carry record exempted a task, granting an exemption by error"


# ---------------------------------------------------------------------------
# An unrecognised gate name fails closed (D14)
# ---------------------------------------------------------------------------


def _gate_names_in_the_dispatch() -> set[str]:
    """Every literal the if-chain compares ``gate_name`` against, read from the source.

    Read rather than imported because the point is to catch a branch added WITHOUT
    registering its name -- which an import of the registry cannot see.
    """
    import re

    source = pathlib.Path(close_gates.__file__).read_text(encoding="utf-8")
    return set(re.findall(r'gate_name == "([a-z_]+)"', source))


def test_an_unrecognised_gate_name_fails_closed():
    """A gate nobody implemented must not be indistinguishable from a gate that passed.

    Gate names arrive as data -- ``business_work_order_types.pre_build_gate``, split on
    ``|`` -- so a typo in a seed row, a rename applied on one side only, or an external
    project's aspirational type row all reach this function as an ordinary string. The
    dispatch used to end in an unconditional ``return True, ""``.
    """
    passed, reason = close_gates.run_gate_check(
        "gate_that_was_never_written",
        planning_root=pathlib.Path("."),
        work_order_id="wo-1",
        project_id="p-1",
        conn=None,
    )
    assert passed is False
    assert "unrecognised gate" in reason
    assert "gate_that_was_never_written" in reason
    # The message has to be actionable: an operator hitting this needs to know what IS
    # valid, not merely that their name is not.
    assert "design_brief_locked" in reason


def test_no_gate_at_all_still_passes():
    """Absence is not a failure. A work order type with no gate declares none, and
    refusing to close it would make the fail-closed change a blockade rather than a check."""
    for empty in (None, ""):
        passed, reason = close_gates.run_gate_check(
            empty,
            planning_root=pathlib.Path("."),
            work_order_id="wo-1",
            project_id="p-1",
            conn=None,
        )
        assert passed is True, f"{empty!r} was refused"
        assert reason == ""


def test_every_implemented_gate_is_registered():
    """The registry must not drift behind the dispatch.

    A branch added without registering its name would make a REAL gate report
    "unrecognised" -- the fail-closed change turning into a false refusal.
    """
    implemented = _gate_names_in_the_dispatch()
    assert implemented, "no gate names parsed -- has the dispatch been restructured?"
    unregistered = implemented - close_gates.KNOWN_GATES
    assert not unregistered, f"implemented but not in KNOWN_GATES: {sorted(unregistered)}"


def test_the_registry_names_nothing_imaginary():
    """The other direction: a registered name with no branch would be advertised in the
    failure message as valid and then fail closed when used."""
    implemented = _gate_names_in_the_dispatch()
    phantom = close_gates.KNOWN_GATES - implemented
    assert not phantom, f"registered but never implemented: {sorted(phantom)}"


def test_every_seeded_work_order_type_names_a_real_gate():
    """What the hole would actually have let through.

    Migration 142 seeds ten work order types, each naming its pre- and post-build gates as
    ``|``-separated text. Nothing joins that column to the dispatch, so this reads the seed
    and checks it -- the one place the two sides are compared.
    """
    import re

    sql = pathlib.Path("core/event_store/migrations/142_lean_baseline.sql").read_text(
        encoding="utf-8"
    )
    block = sql.split("pre_build_gate, build_executor, post_build_gate", 1)[1]
    block = block.split("PRAGMA foreign_keys=ON", 1)[0]

    seeded: set[str] = set()
    for cell in re.findall(r"'([a-z_]+(?:\|[a-z_]+)*)'", block):
        parts = [p for p in cell.split("|") if p]
        if len(parts) > 1 or cell in close_gates.KNOWN_GATES:
            seeded.update(parts)

    assert seeded, "no gate names parsed out of the seed -- has the migration moved?"
    unknown = seeded - close_gates.KNOWN_GATES
    assert not unknown, f"seeded work order types name gates that cannot run: {sorted(unknown)}"


# -- a SQL-CHECK may not ATTACH or PRAGMA ----------------------------------------------------
#
# The rule is the same in `rust/ds-checks` (`attach_and_pragma_are_refused_like_python` and the
# parity cases in executor_parity.rs); the refusal texts are asserted verbatim on both sides.

_ATTACH_REFUSAL = "SQL-CHECK refused: ATTACH and DETACH are not allowed"
_PRAGMA_REFUSAL = "SQL-CHECK refused: PRAGMA statements are not allowed"


def _two_databases(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    import sqlite3

    main, other = tmp_path / "main.db", tmp_path / "other.db"
    for path, value in ((main, "m"), (other, "SECRET")):
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE t (x)")
        conn.execute("INSERT INTO t VALUES (?)", (value,))
        conn.commit()
        conn.close()
    return main, other


def test_attach_and_pragma_are_refused(tmp_path) -> None:
    """ATTACH, DETACH, VACUUM INTO and every PRAGMA statement fail with a reason, in every
    spelling a string match would miss: case, leading whitespace and comments, quoting."""
    from core.work_orders.verify_executor import _run_one_sql_check

    main, other = _two_databases(tmp_path)
    vacuum_target = tmp_path / "copy.db"
    attach = [
        f"ATTACH DATABASE '{other.as_posix()}' AS o",
        f"attach '{other.as_posix()}' as o",
        f"  \n\t/* x */ -- y\n ATTACH '{other.as_posix()}' AS o",
        "ATTACH ':memory:' AS m2",
        "DETACH DATABASE o",
        f"VACUUM INTO '{vacuum_target.as_posix()}'",
    ]
    pragma = [
        "PRAGMA user_version",
        "pragma user_version",
        "  /* c */ -- d\n PrAgMa user_version",
        "PRAGMA query_only = 0",
        "PRAGMA main.cache_size",
        "PRAGMA table_info(t)",
        "PRAGMA no_such_pragma",
        "EXPLAIN PRAGMA user_version",
    ]
    for expr in attach:
        got = _run_one_sql_check(expr, main)
        assert got["passed"] is False, expr
        assert got["error"].startswith(_ATTACH_REFUSAL), (expr, got["error"])
    for expr in pragma:
        got = _run_one_sql_check(expr, main)
        assert got["passed"] is False, expr
        assert got["error"].startswith(_PRAGMA_REFUSAL), (expr, got["error"])
    assert not vacuum_target.exists(), "VACUUM INTO must not have written a file"

    # A PRAGMA whose value is truthy used to PASS a check with no assertion in it.
    import sqlite3

    conn = sqlite3.connect(main)
    conn.execute("PRAGMA user_version = 7")
    conn.close()
    assert _run_one_sql_check("PRAGMA user_version", main)["passed"] is False


def test_a_refused_statement_leaves_the_connection_as_it_found_it(tmp_path) -> None:
    import sqlite3

    from core.work_orders.verify_executor import run_check_query

    main, other = _two_databases(tmp_path)
    conn = sqlite3.connect(f"file:{main}?mode=ro", uri=True)
    try:
        for expr in (f"ATTACH '{other.as_posix()}' AS o", "PRAGMA cache_size = 1234"):
            with pytest.raises(sqlite3.DatabaseError, match="SQL-CHECK refused"):
                run_check_query(conn, expr)
        assert [r[1] for r in conn.execute("PRAGMA database_list")] == ["main"]
        assert conn.execute("PRAGMA cache_size").fetchone()[0] != 1234
        # and the authorizer is gone, so the connection is not left refusing its owner
        assert conn.execute("SELECT x FROM t").fetchone() == ("m",)
    finally:
        conn.close()


def test_a_sql_check_may_still_read_and_may_use_the_pragma_functions(tmp_path) -> None:
    """The policy for the table-valued form: allowed, because SQLite exposes only read-only
    pragmas as functions and docs/authoring/work-orders.md prescribes pragma_table_info."""
    from core.work_orders.verify_executor import _run_one_sql_check

    main, _ = _two_databases(tmp_path)
    for expr in (
        "SELECT 1 WHERE 1 = 1",
        "SELECT COUNT(*) FROM pragma_table_info('t') WHERE name = 'x'",
        "SELECT 1 FROM pragma_table_info('t')",
        "SELECT COUNT(*) FROM pragma_database_list",
        "WITH c AS (SELECT 1 AS v) SELECT v FROM c",
        "SELECT 'PRAGMA ATTACH' ",
    ):
        got = _run_one_sql_check(expr, main)
        assert got["passed"] is True and got["error"] is None, (expr, got)
    # A second statement is still sqlite3's own refusal, not ours.
    got = _run_one_sql_check("SELECT 1; PRAGMA user_version", main)
    assert got["error"] == "You can only execute one statement at a time."


def test_every_python_sql_check_door_refuses_attach_and_pragma(tmp_path) -> None:
    """Four code paths evaluate a SQL-CHECK; each must go through the one refusing door."""
    from core.work_orders.close_gates import _check_originating_symptom, symptom_check_detail
    from core.work_orders.verify_db import _run_sql_checks

    main, other = _two_databases(tmp_path)
    for expr, needle in (
        (f"ATTACH '{other.as_posix()}' AS o", _ATTACH_REFUSAL),
        ("PRAGMA user_version", _PRAGMA_REFUSAL),
    ):
        results = _run_sql_checks(
            [{"title": "t", "acceptance_criteria": f"SQL-CHECK: {expr}"}], main
        )
        assert results["t"][0]["passed"] is False
        assert results["t"][0]["error"].startswith(needle)

        reason = _check_originating_symptom(f"SQL-CHECK: {expr}", main)
        assert reason is not None and needle in reason

        detail = symptom_check_detail(f"SQL-CHECK: {expr}", main)
        assert detail[0]["passed"] is False and detail[0]["error"].startswith(needle)


# -- a SQL-CHECK leaves no state behind for the next check -----------------------------------
#
# `verify_db._run_sql_checks` and `close_gates.symptom_check_detail` run every check of a task
# on ONE read-only connection. `mode=ro` does not cover the temp database or a transaction, so
# a check that could CREATE TEMP TABLE / BEGIN / SAVEPOINT would change what the next one sees.
# The rule is the same in `rust/ds-checks` (`temp_state_is_refused_like_python`).

_STATEMENT_REFUSAL = "SQL-CHECK refused: a check is one read-only SELECT statement"

# Every spelling that is not a read-only SELECT: the three the work order names, the rest of
# the DDL/DML/transaction family, and the shapes whose FIRST authorizer action is a read.
_NOT_A_SELECT = [
    "CREATE TEMP TABLE leak AS SELECT 42 AS v",
    "CREATE TEMPORARY TABLE leak (v)",
    "create temp table leak (v)",
    "  /* x */ -- y\n CREATE TEMP TABLE leak (v)",
    "CREATE TEMP VIEW leak AS SELECT 42 AS v",
    "CREATE TEMP TRIGGER leak AFTER INSERT ON t BEGIN SELECT 1; END",
    "CREATE TABLE leak (v)",
    "BEGIN",
    "begin immediate",
    "BEGIN TRANSACTION",
    "COMMIT",
    "END",
    "ROLLBACK",
    "SAVEPOINT sp",
    "RELEASE sp",
    "ROLLBACK TO sp",
    "INSERT INTO t VALUES ('x')",
    "REPLACE INTO t VALUES ('x')",
    "UPDATE t SET x = 'y'",
    "DELETE FROM t",
    "DROP TABLE t",
    "ANALYZE",
    "WITH c AS (SELECT 1) DELETE FROM t WHERE x IN (SELECT * FROM c)",
    "WITH c AS (SELECT 1) INSERT INTO t SELECT * FROM c",
    "EXPLAIN CREATE TEMP TABLE leak (v)",
]


def test_a_check_cannot_create_temp_state(tmp_path) -> None:
    """A check that creates a temp object, opens a transaction or sets a savepoint is refused
    with a reason (never a quiet "no rows"), in every spelling, and refusing it leaves the
    connection exactly as it was."""
    import sqlite3

    from core.work_orders.verify_executor import _run_one_sql_check, run_check_query

    main, _ = _two_databases(tmp_path)
    for expr in _NOT_A_SELECT:
        got = _run_one_sql_check(expr, main)
        assert got["passed"] is False, expr
        assert got["error"].startswith(_STATEMENT_REFUSAL), (expr, got["error"])

    conn = sqlite3.connect(f"file:{main}?mode=ro", uri=True)
    try:
        for expr in _NOT_A_SELECT:
            with pytest.raises(sqlite3.DatabaseError, match="SQL-CHECK refused"):
                run_check_query(conn, expr)
            assert conn.in_transaction is False, expr
        assert conn.execute("SELECT COUNT(*) FROM sqlite_temp_master").fetchone() == (0,)
        assert conn.execute("SELECT x FROM t").fetchone() == ("m",)
    finally:
        conn.close()

    # the database file is untouched
    check = sqlite3.connect(main)
    try:
        assert check.execute("SELECT x FROM t").fetchall() == [("m",)]
    finally:
        check.close()


def test_a_second_check_cannot_see_the_first_checks_state(tmp_path) -> None:
    """Two checks on ONE connection, through the two doors that share a connection: the first
    tries to leave a temp table, a temp view and an open transaction; the second must see none
    of it. Before the rule the second saw all three."""
    import sqlite3

    from core.work_orders.close_gates import symptom_check_detail
    from core.work_orders.verify_db import _run_sql_checks
    from core.work_orders.verify_executor import run_check_query

    main, _ = _two_databases(tmp_path)
    leakers = (
        "CREATE TEMP TABLE leak AS SELECT 42 AS v",
        "CREATE TEMP VIEW leak_view AS SELECT 42 AS v",
        "BEGIN",
        "SAVEPOINT sp",
    )
    sees_nothing = "SELECT 1 WHERE (SELECT COUNT(*) FROM sqlite_temp_master) = 0"
    sees_the_table = "SELECT v FROM temp.leak"
    sees_the_view = "SELECT v FROM leak_view"

    # symptom_check_detail: one connection for every SQL-CHECK line of the symptom
    symptom = "\n".join(f"SQL-CHECK: {sql}" for sql in (*leakers, sees_nothing))
    detail = symptom_check_detail(symptom, main)
    assert [d["passed"] for d in detail] == [False] * len(leakers) + [True]
    for d in detail[: len(leakers)]:
        assert d["error"].startswith(_STATEMENT_REFUSAL), d
    for probe in (sees_the_table, sees_the_view):
        d = symptom_check_detail(f"{symptom}\nSQL-CHECK: {probe}", main)[-1]
        assert d["passed"] is False and "no such" in d["error"], (probe, d)

    # verify_db._run_sql_checks: one connection for every task
    tasks = [
        {"title": f"leak{i}", "acceptance_criteria": f"SQL-CHECK: {sql}"}
        for i, sql in enumerate(leakers)
    ] + [
        {"title": "table", "acceptance_criteria": f"SQL-CHECK: {sees_the_table}"},
        {"title": "view", "acceptance_criteria": f"SQL-CHECK: {sees_the_view}"},
        {"title": "clean", "acceptance_criteria": f"SQL-CHECK: {sees_nothing}"},
    ]
    results = _run_sql_checks(tasks, main)
    assert results["clean"][0]["passed"] is True
    for title in ("table", "view"):
        assert results[title][0]["passed"] is False
        assert "no such" in results[title][0]["error"], results[title]

    # and the same through the door itself, with the transaction state asserted
    conn = sqlite3.connect(f"file:{main}?mode=ro", uri=True)
    try:
        for sql in leakers:
            with pytest.raises(sqlite3.DatabaseError):
                run_check_query(conn, sql)
        assert conn.in_transaction is False
        assert run_check_query(conn, sees_nothing) == (1,)
    finally:
        conn.close()


def test_a_sql_check_that_is_a_select_is_still_accepted(tmp_path) -> None:
    """The allow-list must not refuse what real checks are made of: every SELECT-shaped form
    (CTE, recursive CTE, VALUES, EXISTS, joins, aggregates, json and pragma table
    functions, sqlite_master)."""
    from core.work_orders.verify_executor import _run_one_sql_check

    main, _ = _two_databases(tmp_path)
    for expr in (
        "SELECT 1",
        "SELECT 1 WHERE EXISTS (SELECT 1 FROM t WHERE x = 'm')",
        "SELECT COUNT(*) FROM t",
        "SELECT 1 FROM t a JOIN t b ON a.x = b.x WHERE a.x = 'm'",
        "SELECT 1 WHERE (SELECT COUNT(*) FROM t) = 1 AND 'm' IN (SELECT x FROM t)",
        "WITH c AS (SELECT 1 AS v) SELECT v FROM c",
        "WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c WHERE n < 3)"
        " SELECT COUNT(*) FROM c",
        "VALUES (1)",
        "SELECT 1 UNION SELECT 2",
        "SELECT json_extract('{\"a\": 1}', '$.a')",
        "SELECT COUNT(*) FROM json_each('[1, 2]')",
        "SELECT COUNT(*) FROM pragma_table_info('t')",
        "SELECT COUNT(*) FROM sqlite_master WHERE name = 't'",
        "SELECT 1 WHERE date('now') IS NOT NULL",
    ):
        got = _run_one_sql_check(expr, main)
        assert got["error"] is None, (expr, got)
        assert got["passed"] is True, (expr, got)
    # EXPLAIN is a read; its first column (the opcode address, 0) is simply falsy.
    assert _run_one_sql_check("EXPLAIN SELECT 1", main)["error"] is None


# -- the authority is read from a home path that is not URL-safe -----------------------


def test_the_readers_open_an_authority_in_a_home_path_with_a_hash_or_percent(odd_home) -> None:
    """The close-gate, queries and structural-invariant readers read the real authority.

    They opened ``file:{path}?mode=ro`` with the path unescaped. A ``#`` ends the path
    there, so a home named ``h#sh`` opened a different, empty database and every reader
    judged "nothing recorded"; ``%41`` is read as ``A``, so a home named ``p%41`` could
    not be opened at all. Each assertion below holds only when the reader saw the rows
    seeded into the database at ``odd_home.db``.
    """
    from core.work_orders import close_gates, structural_invariants, verify_db, verify_executor
    from core.work_orders.close_main import project_repo_root
    from core.work_orders.queries import work_order_project

    db = odd_home.db
    count = "SELECT COUNT(*) FROM business_work_orders"

    # queries: the project lookup answers from the row, not "no such work order".
    assert work_order_project(WORK_ORDER_ID, db_path=db) == PROJECT_ID

    # close_main: the project's checkout is read from business_projects.
    assert project_repo_root(PROJECT_ID, db_path=db) == odd_home.repo

    # close_gates: the originating-symptom gate, and the advisory detail beside it.
    assert close_gates._check_originating_symptom(f"SQL-CHECK: {count}", db) is None
    details = close_gates.symptom_check_detail(f"SQL-CHECK: {count}", db)
    assert [d["tables"] for d in details] == [["business_work_orders"]]

    # verify_db / verify_executor: a SQL-CHECK runs against the authority it names.
    checks = verify_db._run_sql_checks(
        [{"title": "t", "acceptance_criteria": f"SQL-CHECK: {count}"}], db
    )
    assert [(c["passed"], c["error"]) for c in checks["t"]] == [(True, None)]
    one = verify_executor._run_one_sql_check(count, db)
    assert (one["passed"], one["error"], one["result"]) == (True, None, 2)

    # structural invariants: the gate evaluated the work order; it did not fail to read it.
    violations = structural_invariants.check_structure(WORK_ORDER_ID, db_path=db)
    assert violations == []
