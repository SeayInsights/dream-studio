"""The `independent_review` close gate: operator attestation, the envelope requirement and
the acceptance-criteria gate, each exercised through the real gate.
"""

from __future__ import annotations

import json
import pathlib
import re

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

_ATTACH_REFUSAL = (
    "SQL-CHECK refused: ATTACH and DETACH are not allowed -- a check reads only the authority"
    " database (VACUUM INTO attaches its target, so it is refused with them)"
)
_PRAGMA_REFUSAL = (
    "SQL-CHECK refused: PRAGMA statements are not allowed -- a check may not read or change"
    " connection state (the table-valued pragma_*() functions, such as pragma_table_info,"
    " are allowed)"
)


def _two_databases(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    import sqlite3

    main, other = tmp_path / "main.db", tmp_path / "other.db"
    for path, value in ((main, "m"), (other, "SECRET")):
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE t (x)")
        conn.execute(
            "CREATE INDEX ti ON t (x)"
        )  # REINDEX does nothing, and is no action, without one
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
        assert got["error"] == _ATTACH_REFUSAL, (expr, got["error"])
    for expr in pragma:
        got = _run_one_sql_check(expr, main)
        assert got["passed"] is False, expr
        assert got["error"] == _PRAGMA_REFUSAL, (expr, got["error"])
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
        assert results["t"][0]["error"] == needle

        reason = _check_originating_symptom(f"SQL-CHECK: {expr}", main)
        assert reason is not None and needle in reason

        detail = symptom_check_detail(f"SQL-CHECK: {expr}", main)
        assert detail[0]["passed"] is False and detail[0]["error"] == needle


# -- a SQL-CHECK leaves no state behind for the next check -----------------------------------
#
# `verify_db._run_sql_checks` and `close_gates.symptom_check_detail` run every check of a task
# on ONE read-only connection. `mode=ro` does not cover the temp database or a transaction, so
# a check that could CREATE TEMP TABLE / BEGIN / SAVEPOINT would change what the next one sees.
# The rule is the same in `rust/ds-checks` (`temp_state_is_refused_like_python`).

_STATEMENT_REFUSAL = (
    "SQL-CHECK refused: a check is one read-only SELECT statement -- CREATE, INSERT, UPDATE,"
    " DELETE, DROP, ALTER, ANALYZE, REINDEX, BEGIN, COMMIT, ROLLBACK, SAVEPOINT and RELEASE are"
    " not allowed, so a check leaves nothing behind for the next check on the same connection"
)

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
    "ANALYZE t",
    "REINDEX",
    "ALTER TABLE t ADD COLUMN y",
    "ALTER TABLE t RENAME TO u",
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
        assert got["error"] == _STATEMENT_REFUSAL, (expr, got["error"])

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
        assert d["error"] == _STATEMENT_REFUSAL, d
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


# -- a read of a virtual table that writes internally ----------------------------------------
#
# SQLite's rtree module INSERTs and DELETEs its shadow tables (rt_node, rt_rowid, rt_parent)
# while a plain SELECT runs. The authorizer judges every action of a statement, so before this
# rule `SELECT count(*) FROM rt` and `SELECT * FROM pragma_integrity_check` on a database with
# an rtree table were refused as writes, though they only read. The rule now: those actions are
# allowed when the statement's FIRST action is a SELECT and the table written is a shadow table
# of a virtual table the schema declares; every other write is refused wherever it appears.
# The same rule, the same statements and the same texts are in `rust/ds-checks`
# (`a_read_of_a_virtual_table_that_writes_internally_is_accepted`).

_VIRTUAL_TABLE_READS = [
    "SELECT count(*) FROM rt",
    "SELECT 1 WHERE (SELECT count(*) FROM rt) = 2",
    "WITH c AS (SELECT count(*) AS n FROM rt) SELECT n FROM c",
    "SELECT count(*) FROM rt_view",
    "SELECT id FROM rt WHERE x0 >= 0 ORDER BY id",
    "SELECT 1 FROM pragma_integrity_check WHERE integrity_check = 'ok'",
    "SELECT * FROM pragma_integrity_check",
    "SELECT count(*) FROM rt JOIN t ON t.x = 'm'",
]


def _database_with_an_rtree(tmp_path: pathlib.Path) -> pathlib.Path:
    import sqlite3

    db = tmp_path / "rtree.db"
    conn = sqlite3.connect(db)
    try:
        conn.execute("CREATE VIRTUAL TABLE rt USING rtree(id, x0, x1)")
        conn.executemany("INSERT INTO rt VALUES (?, ?, ?)", [(1, 0, 1), (2, 5, 6)])
        conn.execute("CREATE VIEW rt_view AS SELECT id FROM rt")
        conn.execute("CREATE TABLE t (x)")
        conn.execute("INSERT INTO t VALUES ('m')")
        conn.commit()
    finally:
        conn.close()
    return db


def _rows(db: pathlib.Path, sql: str) -> list:
    import sqlite3

    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_a_read_of_a_virtual_table_that_writes_internally_is_accepted(tmp_path) -> None:
    """A plain read of an rtree table, and pragma_integrity_check on a database with one, pass
    through every door; a statement whose later action is a real write is still refused."""
    import sqlite3

    from core.work_orders.verify_executor import _run_one_sql_check, run_check_query

    db = _database_with_an_rtree(tmp_path)
    for expr in _VIRTUAL_TABLE_READS:
        got = _run_one_sql_check(expr, db)
        assert got["error"] is None, (expr, got)
        assert got["passed"] is True, (expr, got)
    assert _run_one_sql_check("SELECT count(*) FROM rt", db)["result"] == 2
    assert _run_one_sql_check("SELECT * FROM pragma_integrity_check", db)["result"] == "ok"

    # on a connection that is NOT read-only, so nothing but the authorizer can stop a write
    conn = sqlite3.connect(db)
    try:
        for expr in _VIRTUAL_TABLE_READS:
            assert run_check_query(conn, expr)[0], expr

        # The later action is a real write, to a plain table, made while a SELECT runs.
        conn.create_function(
            "sneak", 0, lambda: conn.execute("INSERT INTO t VALUES ('z')").rowcount
        )
        for expr in ("SELECT sneak()", "SELECT count(*) FROM rt WHERE sneak() IS NOT NULL"):
            with pytest.raises(sqlite3.DatabaseError) as refused:
                run_check_query(conn, expr)
            assert str(refused.value) == _STATEMENT_REFUSAL, expr
        conn.commit()
    finally:
        conn.close()
    assert _rows(db, "SELECT x FROM t") == [("m",)], "the refused write must not have happened"

    # the rtree read is accepted, but a write to the rtree table itself is not
    for expr in (
        "INSERT INTO rt VALUES (3, 7, 8)",
        "DELETE FROM rt",
        "UPDATE rt SET x1 = 9",
        "INSERT INTO rt_node VALUES (9, x'00')",
        # a write to a shadow table is a write when it is the statement, not a read
        "DELETE FROM rt_node WHERE nodeno = 1",
        "UPDATE rt_node SET data = x'00' WHERE nodeno = 1",
        "WITH c AS (SELECT 1) DELETE FROM rt WHERE id IN (SELECT * FROM c)",
    ):
        got = _run_one_sql_check(expr, db)
        assert got["passed"] is False and got["error"] == _STATEMENT_REFUSAL, (expr, got)
    assert _rows(db, "SELECT count(*) FROM rt") == [(2,)]

    # The same on a connection that opens no transaction of its own (Python's default one does,
    # and the BEGIN it sends is refused on its own): only the authorizer stands between the
    # statement and the shadow table, and a write that IS the statement is refused.
    conn = sqlite3.connect(db, isolation_level=None)
    try:
        for expr in (
            "DELETE FROM rt_node WHERE nodeno = 1",
            "UPDATE rt_node SET data = x'00' WHERE nodeno = 1",
            "INSERT INTO rt_parent VALUES (7, 7)",
        ):
            with pytest.raises(sqlite3.DatabaseError) as refused:
                run_check_query(conn, expr)
            assert str(refused.value) == _STATEMENT_REFUSAL, expr
    finally:
        conn.close()
    assert _rows(db, "SELECT count(*) FROM rt_node") == [(1,)]
    assert _rows(db, "SELECT count(*) FROM rt_parent") == [(0,)]
    assert _rows(db, "SELECT count(*) FROM rt") == [(2,)]


def test_judging_only_the_first_action_is_caught(tmp_path, monkeypatch) -> None:
    """The rtree read is the one statement whose first action is allowed and whose later
    actions are writes, so it is what tells "judge every action" from "judge the first":

    * refusing it again (the over-refusal) fails the first assertion;
    * judging only the first action accepts it even when the write is not a declared virtual
      table's shadow table, which fails the second and third.

    Each assertion opens its own connection: an rtree table keeps the statements it prepared
    on the connection, so only the first read on a connection reaches the authorizer.
    """
    import sqlite3

    from core.work_orders import verify_executor
    from core.work_orders.verify_executor import run_check_query

    db = _database_with_an_rtree(tmp_path)

    conn = sqlite3.connect(db)
    try:
        assert run_check_query(conn, "SELECT count(*) FROM rt") == (2,)
    finally:
        conn.close()

    # Declare no virtual table: the rtree's INSERT and DELETE of rt_node are now writes to
    # tables no virtual table owns, and the same statement is refused. Judging only the first
    # action (a SELECT) accepts it.
    monkeypatch.setattr(verify_executor, "_shadow_table_names", lambda _conn: frozenset())
    conn = sqlite3.connect(db)
    try:
        with pytest.raises(sqlite3.DatabaseError) as refused:
            run_check_query(conn, "SELECT count(*) FROM rt")
        assert str(refused.value) == _STATEMENT_REFUSAL
    finally:
        conn.close()
    monkeypatch.undo()

    # A write to a plain table inside a SELECT, to a table named like a shadow table of no
    # virtual table, is refused whatever the first action was.
    conn = sqlite3.connect(db)
    try:
        conn.execute("CREATE TABLE rtx_node (x)")
        conn.create_function(
            "sneak", 0, lambda: conn.execute("INSERT INTO rtx_node VALUES ('z')").rowcount
        )
        with pytest.raises(sqlite3.DatabaseError) as refused:
            run_check_query(conn, "SELECT sneak()")
        assert str(refused.value) == _STATEMENT_REFUSAL
        assert conn.execute("SELECT count(*) FROM rtx_node").fetchone() == (0,)
    finally:
        conn.close()


# -- which tables are a virtual table's shadow tables -----------------------------------------
#
# The same rule, the same statements, in `rust/ds-checks` (`a_write_to_a_prefix_sharing_virtual_
# table_is_refused`, and the lib tests of `executor.rs`).

_PREFIX_SHARING = """
    CREATE VIRTUAL TABLE rt USING rtree(id, x0, x1);
    CREATE VIRTUAL TABLE rt_aux USING rtree(id, a, b);
    CREATE VIRTUAL TABLE ft USING fts5(c);
    CREATE VIRTUAL TABLE ft_x USING fts5(c);
    CREATE VIRTUAL TABLE f4 USING fts4(c);
    CREATE VIRTUAL TABLE f4_x USING fts4(c);
    CREATE VIRTUAL TABLE f3 USING fts3(c);
    CREATE VIRTUAL TABLE f3_x USING fts3(c);
    INSERT INTO rt VALUES (1, 0, 1);
    INSERT INTO rt_aux VALUES (1, 0, 1);
    INSERT INTO ft VALUES ('a');
    INSERT INTO ft_x VALUES ('a');
    INSERT INTO f4 VALUES ('a');
    INSERT INTO f4_x VALUES ('a');
    INSERT INTO f3 VALUES ('a');
    INSERT INTO f3_x VALUES ('a');
"""


def test_the_module_is_read_from_the_stored_statement() -> None:
    from core.work_orders.verify_executor import _using_module

    for sql, module in (
        ("CREATE VIRTUAL TABLE F5 USING fts5(a)", "fts5"),
        ('CREATE VIRTUAL TABLE "a b" USING fts5(a)', "fts5"),
        ("CREATE VIRTUAL TABLE q USING   rtree (id,x0,x1)", "rtree"),
        ("CREATE VIRTUAL TABLE [x] using FTS4(a)", "fts4"),
        ("create virtual table `x y` USING rtree_i32(a)", "rtree_i32"),
        ('CREATE VIRTUAL TABLE "a""b" USING rtree_i32(a)', "rtree_i32"),
        # a comment after the name is not part of it, and hides nothing
        ("CREATE VIRTUAL TABLE x/*a USING rtree*/ USING fts5vocab(fv,'row')", "fts5vocab"),
        ("CREATE VIRTUAL TABLE y--a USING fts5\n USING fts3tokenize", "fts3tokenize"),
        ("CREATE VIRTUAL TABLE /*c*/ z -- c\n USING /*d*/ rtree(a)", "rtree"),
        ("CREATE VIRTUAL TABLE z USING/*d*/rtree(a)", "rtree"),
        ("CREATE VIRTUAL TABLE z /* USING rtree", None),
        ("CREATE VIRTUAL TABLE z -- USING rtree", None),
        # a quoted module is the module
        ('CREATE VIRTUAL TABLE x USING "rtree"(a)', "rtree"),
        ("CREATE VIRTUAL TABLE x USING [rtree](a)", "rtree"),
        ("CREATE VIRTUAL TABLE x USING `RTree`(a)", "rtree"),
        ("CREATE VIRTUAL TABLE x USING 'fts5'(a)", "fts5"),
        ('CREATE VIRTUAL TABLE x USING ""(a)', None),
        # whitespace is SQLite's five characters, not str.isspace's wider set (U+001C is one of
        # the difference), and case folding is ASCII only (U+0130 is not an I)
        ("CREATE VIRTUAL TABLE\x1cx USING rtree(a)", None),
        ("CREATE VIRTUAL TABLE x\x1cUSING rtree(a)", None),
        ("CREATE VIRTUAL TABLE x USING\x1crtree(a)", None),
        ("CREATE VIRTUAL TABLE x\x0c USING\x0crtree(a)", "rtree"),
        ("CREATE VIRTUAL TABLE x USING rtree\x1c(a)", "rtree"),
        ('CREATE VIRTUAL TABLE "x"\x85USING rtree(a)', None),
        ('CREATE VIRTUAL TABLE "x"\xa0USING rtree(a)', None),
        ('CREATE VIRTUAL TABLE "x"\u2028USING rtree(a)', None),
        ('CREATE VIRTUAL TABLE "x"\x1cUSING rtree(a)', None),
        ("CREATE VIRTUAL TABLE x USING r\u0130tree(a)", "r\u0130tree"),
        ("CR\u0130ATE VIRTUAL TABLE x USING rtree(a)", None),
        ("CREATE VIRTUAL TABLE x USINGfts5", None),
        ("CREATE VIRTUAL TABLE x USING", None),
        ('CREATE VIRTUAL TABLE "x USING fts5(a)', None),
        ("CREATE TABLE x (a)", None),
        ("", None),
    ):
        assert _using_module(sql) == module, sql


def test_a_shadow_table_is_a_suffix_its_module_creates_of_a_name_nothing_else_declares(
    tmp_path,
) -> None:
    import sqlite3

    from core.work_orders.verify_executor import _shadow_table_names

    conn = sqlite3.connect(tmp_path / "many.db")
    try:
        conn.executescript(_PREFIX_SHARING + """
            CREATE VIRTUAL TABLE "a b" USING fts5(c);
            CREATE VIRTUAL TABLE Mixed USING rtree(id, x0, x1);
            CREATE VIEW rt_view AS SELECT 1;
            CREATE TABLE rt_foo (x);
            """)
        shadows = _shadow_table_names(conn)
    finally:
        conn.close()
    rtree = ("node", "rowid", "parent")
    fts5 = ("data", "idx", "content", "docsize", "config")
    fts3 = ("content", "segments", "segdir")
    fts4 = ("content", "segments", "segdir", "docsize", "stat")
    expected = {
        f"{name}_{suffix}"
        for names, suffixes in (
            (("rt", "rt_aux", "mixed"), rtree),
            (("ft", "ft_x", "a b"), fts5),
            (("f4", "f4_x"), fts4),
            (("f3", "f3_x"), fts3),
        )
        for name in names
        for suffix in suffixes
    }
    assert shadows == expected  # lower-cased, and nothing else
    for not_shadow in ("rt", "rt_aux", "ft_x", "f4_x", "rt_view", "rt_foo", "rt_aux_x", "ft_node"):
        assert not_shadow not in shadows, not_shadow


def test_a_module_that_is_not_listed_has_no_shadow_tables() -> None:
    """A module outside the whitelist has no shadow table a read may write, however it is
    spelled, and a comment or a quote cannot make a table another module's."""
    from core.work_orders.verify_executor import _shadow_tables_of

    def rows(sql: str) -> list:
        return [("table", "t0", sql)]

    for sql in (
        "CREATE VIRTUAL TABLE t0 USING fts5vocab(ft, 'row')",
        "CREATE VIRTUAL TABLE t0 USING fts3tokenize(simple)",
        "CREATE VIRTUAL TABLE t0 USING dbstat",
        "CREATE VIRTUAL TABLE t0 USING mymodule(a, b)",
        "CREATE VIRTUAL TABLE t0 USING rtree_x(a)",
        "CREATE VIRTUAL TABLE t0 USING \"fts5vocab\"(ft, 'row')",
        "CREATE VIRTUAL TABLE t0/*a USING rtree*/ USING fts5vocab(ft,'row')",
        "CREATE VIRTUAL TABLE t0--a USING fts5\n USING fts3tokenize",
        "CREATE VIRTUAL TABLE t0 USING",
        "CREATE VIRTUAL TABLE t0",
        "CREATE VIRTUAL TABLE t0\x1cUSING rtree(a)",
    ):
        assert _shadow_tables_of(rows(sql)) == frozenset(), sql
    # and the listed ones, spelled in the ways that used to over-refuse
    for sql in (
        'CREATE VIRTUAL TABLE t0 USING "rtree"(id, a, b)',
        "CREATE VIRTUAL TABLE t0 USING [rtree](id, a, b)",
        "CREATE VIRTUAL TABLE t0 /*c*/ USING /*c*/ rtree(id, a, b)",
    ):
        assert _shadow_tables_of(rows(sql)) == {"t0_node", "t0_rowid", "t0_parent"}, sql


def test_the_predicted_shadow_tables_are_the_ones_sqlite_creates() -> None:
    """The suffix list, checked against SQLite itself: create each module's table and compare
    the shadow tables predicted with the tables SQLite created. For the default options they are
    equal; an option can only make SQLite create fewer."""
    import sqlite3

    from core.work_orders.verify_executor import _shadow_table_names

    def created(conn) -> set:
        return {
            name
            for (name,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
                " AND sql NOT LIKE 'CREATE VIRTUAL TABLE%' AND name != 't'"
            )
        }

    for sql, exactly in (
        ("CREATE VIRTUAL TABLE v USING rtree(id, x0, x1)", True),
        ("CREATE VIRTUAL TABLE v USING rtree_i32(id, x0, x1)", True),
        ("CREATE VIRTUAL TABLE v USING fts5(c)", True),
        ("CREATE VIRTUAL TABLE v USING fts4(c)", True),
        ("CREATE VIRTUAL TABLE v USING fts3(c)", True),
        ("CREATE VIRTUAL TABLE v USING fts5(c, content='')", False),
        ("CREATE VIRTUAL TABLE v USING fts5(c, columnsize=0)", False),
        ("CREATE VIRTUAL TABLE v USING fts5(c, content='t', content_rowid='id')", False),
        ("CREATE VIRTUAL TABLE v USING fts4(c, content='')", False),
        ("CREATE VIRTUAL TABLE v USING fts4(c, content='t')", False),
        ("CREATE VIRTUAL TABLE v USING fts4(c, matchinfo=fts3)", False),
        ("CREATE VIRTUAL TABLE v USING fts4(c, notindexed=c)", False),
        ("CREATE VIRTUAL TABLE v USING fts3(c, tokenize=porter)", False),
    ):
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, c)")
            conn.execute(sql)
            predicted, actual = _shadow_table_names(conn), created(conn)
        finally:
            conn.close()
        assert actual <= predicted, (sql, actual, predicted)
        if exactly:
            assert predicted == actual, sql

    # modules with no shadow tables create none, and are predicted none
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(
            "CREATE VIRTUAL TABLE ft USING fts5(c);"
            "CREATE VIRTUAL TABLE fv USING fts5vocab(ft, 'row');"
            "CREATE VIRTUAL TABLE tk USING fts3tokenize(simple);"
        )
        ft = {f"ft_{s}" for s in ("data", "idx", "content", "docsize", "config")}
        assert _shadow_table_names(conn) == ft
        assert created(conn) == ft
    finally:
        conn.close()


def test_a_name_another_table_or_view_already_has_is_not_a_shadow_table() -> None:
    """SQLite will not create such a schema, so this is over the rows themselves: a virtual
    table or a view that is called ``rt_node`` is not the rtree's shadow table, whatever the
    case, and the shadow tables that are not taken stay."""
    from core.work_orders.verify_executor import _shadow_tables_of

    rtree = "CREATE VIRTUAL TABLE rt USING rtree(id, x0, x1)"
    rows = [
        ("table", "rt", rtree),
        ("table", "RT_node", "CREATE VIRTUAL TABLE RT_node USING fts5(a)"),
        ("view", "Rt_Parent", "CREATE VIEW Rt_Parent AS SELECT 1"),
        ("table", "rt_rowid", 'CREATE TABLE "rt_rowid"(rowid INTEGER PRIMARY KEY,nodeno)'),
        ("table", "plain", None),
    ]
    shadows = _shadow_tables_of(rows)
    assert "rt_node" not in shadows and "rt_parent" not in shadows
    assert "rt_rowid" in shadows
    assert {"rt_node_data", "rt_node_idx"} <= shadows  # the fts5 table's own shadow tables


def test_a_virtual_table_that_shares_a_prefix_is_not_a_shadow_table(tmp_path) -> None:
    """`rt_aux` is a second rtree table, not a shadow table of `rt`; `ft_x` is not `ft`'s. With
    the authorizer the ONLY guard (a read-write connection that opens no transaction), a write
    to either is refused and the database file does not change. Connecting an rtree table
    prepares statements of its own, so such a statement can START with a SELECT: the first
    action is not the whole test."""
    import sqlite3

    from core.work_orders.verify_executor import run_check_query

    db = tmp_path / "prefix.db"
    conn = sqlite3.connect(db)
    conn.executescript(_PREFIX_SHARING + "CREATE VIRTUAL TABLE Mixed USING rtree(id, x0, x1);")
    conn.execute("INSERT INTO Mixed VALUES (1, 0, 1)")
    conn.commit()
    conn.close()
    before = db.read_bytes()

    def run(sql: str):
        conn = sqlite3.connect(db, isolation_level=None)
        try:
            return run_check_query(conn, sql)
        finally:
            conn.close()

    # every one of them is read, whatever the case of its name
    for table in ("rt", "rt_aux", "Mixed", "mixed", "MIXED", "ft", "ft_x", "f4", "f4_x", "f3_x"):
        assert run(f"SELECT count(*) FROM {table}") == (1,), table
    assert run("SELECT count(*) FROM ft_x WHERE ft_x MATCH 'a'") == (1,)

    # rtree: the refusal class is the same on every SQLite (the module prepares SELECTs)
    for sql in (
        "DELETE FROM rt_aux",
        "UPDATE rt_aux SET b = 9",
        "INSERT INTO rt_aux VALUES (2, 0, 1)",
        "DELETE FROM rt_aux_node WHERE nodeno = 1",
    ):
        with pytest.raises(sqlite3.DatabaseError) as refused:
            run(sql)
        assert str(refused.value) == _STATEMENT_REFUSAL, sql

    # FTS: connecting an FTS table prepares `PRAGMA data_version`, and whether that comes before
    # the DELETE or UPDATE that named the table depends on the SQLite version, so the statement
    # is refused as "a PRAGMA statement" on some versions and as "not a read-only SELECT" on
    # others. The verdict is the same everywhere; only the class is a version difference.
    for sql in (
        "DELETE FROM ft_x",
        "UPDATE ft_x SET c = 'z'",
        "DELETE FROM f4_x",
        "UPDATE f4_x SET c = 'z'",
        "DELETE FROM f3_x",
        "UPDATE f3_x SET c = 'z'",
    ):
        with pytest.raises(sqlite3.DatabaseError) as refused:
            run(sql)
        assert str(refused.value) in (_STATEMENT_REFUSAL, _PRAGMA_REFUSAL), sql

    # a write to a REAL shadow table is a plain table write: the statement refusal, always
    for sql in (
        "DELETE FROM ft_data",
        "UPDATE ft_content SET c0 = 'q'",
        "DELETE FROM ft_x_idx",
        "DELETE FROM f4_segdir",
        "UPDATE f4_content SET c0c = 'q'",
        "UPDATE f3_x_segments SET block = x'00'",
    ):
        with pytest.raises(sqlite3.DatabaseError) as refused:
            run(sql)
        assert str(refused.value) == _STATEMENT_REFUSAL, sql

    assert db.read_bytes() == before, "a refused write changed the database file"


def test_a_write_that_is_not_to_a_shadow_table_of_main_is_refused(tmp_path) -> None:
    """The database name and the case of the names count: `rt_node` in the temp database or an
    attached one is not `rt`'s shadow table; a table is matched ignoring case; and a suffix the
    module does not create is no shadow table (`rt_foo`)."""
    import sqlite3

    from core.work_orders.verify_executor import run_check_query

    other = tmp_path / "other.db"
    conn = sqlite3.connect(other)
    conn.execute("CREATE TABLE rt_node (x)")
    conn.commit()
    conn.close()

    db = tmp_path / "main.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE VIRTUAL TABLE rt USING rtree(id, x0, x1); INSERT INTO rt VALUES (1, 0, 1);"
        "CREATE TABLE rt_foo (x);"
    )
    conn.commit()
    conn.close()

    conn = sqlite3.connect(db, isolation_level=None)
    try:
        conn.execute("CREATE TEMP TABLE rt_node (x)")
        conn.execute(f"ATTACH '{other.as_posix()}' AS aux")
        for target in ("temp.rt_node", "aux.rt_node", "rt_foo"):
            conn.create_function(
                "sneak", 0, lambda t=target: conn.execute(f"INSERT INTO {t} VALUES (1)").rowcount
            )
            with pytest.raises(sqlite3.DatabaseError) as refused:
                run_check_query(conn, "SELECT sneak()")
            assert str(refused.value) == _STATEMENT_REFUSAL, target
        for table in ("temp.rt_node", "aux.rt_node", "main.rt_foo"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,), table
    finally:
        conn.close()


def test_a_virtual_table_declared_in_any_case_is_read(tmp_path) -> None:
    """SQLite names the shadow tables as the table was declared (`Rt_node`) and compares names
    without regard to case, so the check must too: refusing this read is the over-refusal."""
    import sqlite3

    from core.work_orders.verify_executor import _run_one_sql_check, _shadow_table_names

    db = tmp_path / "case.db"
    conn = sqlite3.connect(db)
    try:
        conn.execute("CREATE VIRTUAL TABLE Rt USING rtree(id, x0, x1)")
        conn.execute("INSERT INTO Rt VALUES (1, 0, 1)")
        conn.commit()
        assert {r[0] for r in conn.execute("SELECT name FROM sqlite_master")} >= {"Rt_node"}
        assert _shadow_table_names(conn) == {"rt_node", "rt_rowid", "rt_parent"}
    finally:
        conn.close()
    for table in ("Rt", "rt", "RT"):
        got = _run_one_sql_check(f"SELECT count(*) FROM {table}", db)
        assert got["error"] is None and got["result"] == 1, (table, got)


# -- the refusal texts, in full, and the document that lists them -----------------------------

_REFUSED_KINDS = (
    "ATTACH",
    "DETACH",
    "VACUUM INTO",
    "PRAGMA",
    "CREATE",
    "INSERT",
    "UPDATE",
    "DELETE",
    "DROP",
    "ALTER",
    "ANALYZE",
    "REINDEX",
    "BEGIN",
    "COMMIT",
    "ROLLBACK",
    "SAVEPOINT",
    "RELEASE",
)


def test_the_refusal_text_is_asserted_in_full_and_documented() -> None:
    """The three refusal texts are asserted whole (the other tests compare them with ==, so a
    Python-only edit to one fails here rather than only in the Rust parity run), they name every
    kind of statement a check may not be, and docs/authoring/work-orders.md names the same."""
    from core.work_orders import verify_executor as ve

    assert ve._REFUSE_ATTACH == _ATTACH_REFUSAL
    assert ve._REFUSE_PRAGMA == _PRAGMA_REFUSAL
    assert ve._REFUSE_STATEMENT == _STATEMENT_REFUSAL

    statement_kinds = _REFUSED_KINDS[4:]
    for kind in statement_kinds:
        assert re.search(rf"\b{kind}\b", _STATEMENT_REFUSAL), kind
    assert "ATTACH and DETACH" in _ATTACH_REFUSAL and "VACUUM INTO" in _ATTACH_REFUSAL
    assert "PRAGMA statements" in _PRAGMA_REFUSAL

    doc = (pathlib.Path(__file__).resolve().parents[2] / "docs/authoring/work-orders.md").read_text(
        encoding="utf-8"
    )
    section = doc[doc.index("## SQL-CHECK Convention") :]
    section = section[: section.index("### Examples")]
    for kind in _REFUSED_KINDS:
        assert f"`{kind}`" in section, f"docs/authoring/work-orders.md does not list {kind}"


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
