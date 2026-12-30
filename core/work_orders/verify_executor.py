"""Executable check runner (SQL-CHECK / TEST-CHECK) for work orders.

WO-GF-WO-LIFECYCLE: split from ``core/work_orders/verify.py``. Holds the
per-check-kind runners and the top-level ``run_executable_checks`` dispatcher,
plus the best-effort validation.result_recorded telemetry emission. No logic
changes — extracted verbatim from the original module.
"""

from __future__ import annotations

import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

from core.projects.standards import targeted_command
from core.config.sqlite_readonly import connect_read_only

#: THE PREDICATE THAT DECIDES WHETHER A CRITERION IS ADJUDICATED BY MACHINE.
#
# Named here, at the executor, because the executor is the authority on what the
# executor can run -- and because a second site now reports coverage against it
# (`core.gates.deterministic_evidence.acceptance_criteria_determinism`). That site
# began with its own regex naming three kinds and tolerating a space before the
# colon; measured against this one it disagreed in both directions, reporting
# `PERF-CHECK:` as prose (detected here, then failed closed below) and
# `TEST-CHECK :` as executable (not seen here at all). Two agreeing copies would
# only have deferred that, so there is one definition and the report imports it.
#
# Matched against a STRIPPED line. Group 1 is the token, group 2 the expression.
_CHECK_TOKEN = re.compile(r"^([A-Z][A-Z0-9_]*-CHECK):\s*(.*)", re.IGNORECASE)


def check_token(raw_line: str) -> "re.Match[str] | None":
    """Apply the check predicate to one raw acceptance-criteria line.

    Returns the match (group 1 the token, group 2 the expression) or None when the
    line names no check. THE APPLICATION IS SHARED, NOT ONLY THE PATTERN, and that
    distinction was found by audit rather than by reasoning: with `_CHECK_TOKEN`
    shared but each caller stripping for itself, deleting the coverage report's own
    `.strip()` left all 30 of its tests green while an indented `  TEST-CHECK: x`
    became a criterion this module EXECUTES and that report calls prose. A shared
    constant cannot prevent a caller from applying it differently; a shared function
    can, so `core.gates.deterministic_evidence` calls this rather than matching.

    `_CHECK_TOKEN` is read here as a module global at call time, which is also what
    lets a test mutate the predicate and observe it through this function no matter
    where the caller imported it -- the previous test only worked because one import
    happened to sit inside a function body.
    """
    line = raw_line.strip()
    if not line:
        return None
    return _CHECK_TOKEN.match(line)


# Timeout in seconds for TEST-CHECK subprocess calls.
_TEST_CHECK_TIMEOUT = 300

# ── SQL-CHECK semantics (authoritative — see also docs/authoring/work-orders.md) ──
#
# A SQL-CHECK acceptance criterion MUST be written in the form:
#
#   SQL-CHECK: SELECT 1 WHERE <condition>
#
# so that a FALSE condition yields ZERO rows, which is an explicit HARD FAIL.
#
# HARD FAIL cases:
#   1. Zero rows returned — the WHERE condition evaluated to false (or no table rows
#      matched).  Error message: "SQL-CHECK returned no rows — condition false".
#   2. The first column value is falsy (NULL, 0, empty string).
#   3. The query raises an exception.
#
# PASS: exactly one or more rows are returned AND the first column value is truthy.
#
# Discouraged (but still handled) form:
#   SQL-CHECK: SELECT COUNT(*) FROM t WHERE cond
#
# COUNT(*) always returns one row, so "zero rows = fail" cannot fire.  A COUNT
# of zero (falsy) still fails via case 2, but a COUNT of 1 passes even when only
# a single incidentally-matching row exists — this masks bulk/threshold errors.
# Prefer the SELECT 1 WHERE form so false conditions yield zero rows.
#
# WHAT A SQL-CHECK MAY NOT DO (enforced by ``run_check_query``, mirrored by
# ``rust/ds-checks`` ``run_sql_check`` with the same refusal text):
#
#   * ATTACH / DETACH -- a check reads the authority database and nothing else. SQLite
#     reports ``VACUUM INTO '<file>'`` to the authorizer as an ATTACH, so it is refused with
#     them (a ``mode=ro`` connection does NOT stop it: measured, it writes the file).
#   * PRAGMA statements -- they read and change connection state (``PRAGMA query_only = 0``).
#     The table-valued FUNCTION form (``SELECT ... FROM pragma_table_info('t')``) is ALLOWED:
#     SQLite only exposes pragmas as functions when they are read-only, and a documented
#     authoring pattern (docs/authoring/work-orders.md) uses it for schema checks.
#   * Anything that is not a read-only SELECT -- CREATE (a TEMP table or view lives on a
#     read-only connection), INSERT, UPDATE, DELETE, DROP, ALTER, ANALYZE, REINDEX, BEGIN,
#     COMMIT, ROLLBACK, SAVEPOINT, RELEASE. ``verify_db`` and ``close_gates`` run several
#     checks on ONE connection, so a check that leaves a temp table or an open transaction
#     behind changes what the next check sees; a check is one SELECT-shaped statement and
#     leaves nothing.
#
# The rule lives in a SQLite authorizer, which sees the parsed statement, not in a string
# match on the text -- so leading whitespace, comments, mixed case and quoting cannot hide a
# statement from it. The authorizer reports every pragma the same way (SQLITE_PRAGMA), so the
# statement/function split is "was PRAGMA the FIRST thing the statement did": a PRAGMA
# statement's first authorizer call is the pragma itself, a SELECT's is the SELECT. The
# rest is an allow-list over EVERY action the statement performs, not only its first (a
# statement is read-only only if all of it is): SELECT, READ, FUNCTION and RECURSIVE are the
# whole of a read-only query, and any other action is refused. A second statement after the
# first is refused by sqlite3 itself ("one statement at a time").
#
# One exception, because a read is not always only reads: while a SELECT runs, a virtual table
# module can write the shadow tables it owns (SQLite's rtree INSERTs and DELETEs rt_node,
# rt_rowid and rt_parent during ``SELECT count(*) FROM rt`` and during
# ``pragma_integrity_check``). Those INSERT, UPDATE and DELETE actions are allowed when, and
# only when, the statement's FIRST action is SELECT AND the table written is a shadow table in
# the main database: ``<declared virtual table>_<suffix>``, where the suffix is one SQLite
# really creates for that table's module (``_SHADOW_SUFFIXES``), and the name is not itself a
# declared virtual table or view. The first-action test alone is NOT enough: connecting an
# rtree table prepares statements of its own, so a write to a virtual table can start with a
# SELECT. The name test is what keeps ``rt_aux`` (a second rtree table that merely shares
# a prefix with ``rt``) from passing as ``rt``'s shadow table. Anything else that writes, a
# plain table, sqlite_master, a CREATE, is refused wherever in the statement it appears.
#
# One thing it cannot see: ``VACUUM temp`` performs no authorizer action at all. It rewrites
# the temp file without changing a row, so no later check can tell, and it is left alone.

_REFUSE_ATTACH = (
    "SQL-CHECK refused: ATTACH and DETACH are not allowed -- a check reads only the authority"
    " database (VACUUM INTO attaches its target, so it is refused with them)"
)
_REFUSE_PRAGMA = (
    "SQL-CHECK refused: PRAGMA statements are not allowed -- a check may not read or change"
    " connection state (the table-valued pragma_*() functions, such as pragma_table_info,"
    " are allowed)"
)
_REFUSE_STATEMENT = (
    "SQL-CHECK refused: a check is one read-only SELECT statement -- CREATE, INSERT, UPDATE,"
    " DELETE, DROP, ALTER, ANALYZE, REINDEX, BEGIN, COMMIT, ROLLBACK, SAVEPOINT and RELEASE are"
    " not allowed, so a check leaves nothing behind for the next check on the same connection"
)


_CREATE_VIRTUAL = "CREATE VIRTUAL TABLE"

# The tables each virtual table module creates beside the table itself: ``<name>_<suffix>``.
# A module that is not here has no shadow table a read may write.
_SHADOW_SUFFIXES: dict[str, tuple[str, ...]] = {
    "rtree": ("node", "rowid", "parent"),
    "rtree_i32": ("node", "rowid", "parent"),
    "fts5": ("data", "idx", "content", "docsize", "config"),
    # fts4 adds docsize and stat to what fts3 creates; SQLite creates neither for fts3
    "fts4": ("content", "segments", "segdir", "docsize", "stat"),
    "fts3": ("content", "segments", "segdir"),
}

# SQLite compares names without regard to ASCII case only, and its tokenizer's whitespace is
# these five characters. Python's ``str.lower()``, ``upper()`` and ``isspace()`` know more
# (U+212A, U+0131, U+001C), and ``rust/ds-checks`` must agree character for character.
_ASCII_LOWER = {ord(c): ord(c) + 32 for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"}
_SQL_SPACE = " \t\n\f\r"


def _ascii_lower(text: str) -> str:
    return text.translate(_ASCII_LOWER)


def _skip_trivia(sql: str, i: int) -> int:
    """Skip SQLite whitespace and comments (``/* */``, ``-- `` to the end of the line)."""
    n = len(sql)
    while i < n:
        if sql[i] in _SQL_SPACE:
            i += 1
        elif sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            i = n if end < 0 else end + 2
        elif sql.startswith("--", i):
            end = sql.find("\n", i)
            i = n if end < 0 else end
        else:
            break
    return i


def _is_ident_char(char: str) -> bool:
    """A character of an unquoted identifier: ASCII letters, digits, ``_`` and ``$``, or any
    character above ASCII (which is how SQLite tokenizes one)."""
    return (char.isascii() and (char.isalnum() or char in "_$")) or ord(char) > 127


def _read_name(sql: str, i: int) -> tuple[str, int] | None:
    """One identifier at ``i``: quoted (``"x"``, ``'x'``, backtick, ``[x]``) or bare. Returns the
    name as written, quotes removed, and the index after it; ``None`` when there is none."""
    n = len(sql)
    if i < n and sql[i] in "\"`'[":
        close = "]" if sql[i] == "[" else sql[i]
        j, text = i + 1, []
        while j < n:
            if sql[j] == close:
                if close != "]" and sql[j + 1 : j + 2] == close:
                    text.append(close)
                    j += 2
                    continue
                return "".join(text), j + 1
            text.append(sql[j])
            j += 1
        return None
    j = i
    while j < n and _is_ident_char(sql[j]):
        j += 1
    return (sql[i:j], j) if j > i else None


def _using_module(sql: str) -> str | None:
    """The module a ``CREATE VIRTUAL TABLE <name> USING <module>(...)`` names, lower-cased.

    ``None`` for anything the parse does not recognise, which allows nothing. SQLite stores the
    statement as typed, from the table name on, with the schema prefix removed, so comments and
    quoting survive: ``x/*a USING rtree*/ USING fts5vocab(...)`` is an fts5vocab table, and
    ``USING "rtree"`` is an rtree one.
    """
    if _ascii_lower(sql[: len(_CREATE_VIRTUAL)]) != _CREATE_VIRTUAL.lower():
        return None
    i = _skip_trivia(sql, len(_CREATE_VIRTUAL))
    name = _read_name(sql, i)
    if name is None:
        return None
    i = _skip_trivia(sql, name[1])
    if _ascii_lower(sql[i : i + 5]) != "using":
        return None
    i += 5
    if i < len(sql) and _is_ident_char(sql[i]):  # USINGfts5
        return None
    module = _read_name(sql, _skip_trivia(sql, i))
    return _ascii_lower(module[0]) if module and module[0] else None


def _shadow_table_names(conn: Any) -> frozenset[str]:
    """The lower-cased names of the shadow tables of the virtual tables the main schema declares.

    ``<virtual table>_<suffix>`` for each suffix the table's module creates, leaving out any
    name that is itself a declared virtual table or a view (``rt_aux``, a second rtree table,
    is not a shadow table of ``rt``). Read before the authorizer is installed, because the
    authorizer judges every statement the connection prepares, this one included. A schema
    that cannot be read has none; the check's own statement then reports the real error.
    """
    import sqlite3 as _sqlite3

    try:
        rows = conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE type IN ('table', 'view')"
        ).fetchall()
    except _sqlite3.DatabaseError:
        return frozenset()
    return _shadow_tables_of(rows)


def _shadow_tables_of(rows: Any) -> frozenset[str]:
    """``_shadow_table_names`` over the ``(type, name, sql)`` rows of the schema."""
    declared: dict[str, tuple[str, ...]] = {}
    taken: set[str] = set()
    for kind, name, sql in rows:
        name = _ascii_lower(str(name))
        if kind == "view":
            taken.add(name)
        elif isinstance(sql, str) and _ascii_lower(sql[:20]) == _CREATE_VIRTUAL.lower():
            taken.add(name)
            declared[name] = _SHADOW_SUFFIXES.get(_using_module(sql) or "", ())
    return frozenset(
        shadow
        for name, suffixes in declared.items()
        for shadow in (f"{name}_{suffix}" for suffix in suffixes)
        if shadow not in taken
    )


def run_check_query(conn: Any, expr: str) -> Any:
    """Run one SQL-CHECK ``expr`` on ``conn`` and return its first row (or None).

    The single door every Python SQL-CHECK evaluation goes through. ATTACH, DETACH, a PRAGMA
    statement and every statement that is not a read-only SELECT are refused by an
    authorizer, raised as ``sqlite3.DatabaseError`` whose message is the reason (callers
    already report ``str(exc)``), so a refusal is an error and never a quiet "no rows".
    """
    import sqlite3 as _sqlite3

    read_only = {
        _sqlite3.SQLITE_SELECT,
        _sqlite3.SQLITE_READ,
        _sqlite3.SQLITE_FUNCTION,
        _sqlite3.SQLITE_RECURSIVE,
    }

    # A write a virtual table module makes while a SELECT runs. See the comment above.
    module_writes = {_sqlite3.SQLITE_INSERT, _sqlite3.SQLITE_UPDATE, _sqlite3.SQLITE_DELETE}
    shadow_tables = _shadow_table_names(conn)

    refused: list[str] = []
    first_action: list[int] = []

    def _authorize(action: int, table: Any = None, *_names: Any) -> int:
        if not first_action:
            first_action.append(action)
        database = _names[1] if len(_names) > 1 else None
        if (
            action in module_writes
            and first_action[0] == _sqlite3.SQLITE_SELECT
            and database == "main"
            and isinstance(table, str)
            and _ascii_lower(table) in shadow_tables
        ):
            return _sqlite3.SQLITE_OK
        if action in (_sqlite3.SQLITE_ATTACH, _sqlite3.SQLITE_DETACH):
            refused.append(_REFUSE_ATTACH)
            return _sqlite3.SQLITE_DENY
        if action == _sqlite3.SQLITE_PRAGMA:
            if first_action[0] == _sqlite3.SQLITE_PRAGMA:
                refused.append(_REFUSE_PRAGMA)
                return _sqlite3.SQLITE_DENY
            return _sqlite3.SQLITE_OK
        if action not in read_only:
            refused.append(_REFUSE_STATEMENT)
            return _sqlite3.SQLITE_DENY
        return _sqlite3.SQLITE_OK

    conn.set_authorizer(_authorize)
    try:
        return conn.execute(expr).fetchone()
    except _sqlite3.DatabaseError as exc:
        if refused:
            raise _sqlite3.DatabaseError(refused[0]) from exc
        raise
    finally:
        conn.set_authorizer(None)


def _run_one_sql_check(expr: str, db_path: Path) -> dict[str, Any]:
    """Execute a single SQL-CHECK expression.  Returns {kind, expr, passed, result, error}.

    Zero rows returned is an explicit HARD FAIL — it means the WHERE condition
    evaluated to false.  Use ``SELECT 1 WHERE <condition>`` so that a false
    condition yields zero rows = fail.  ``COUNT(*)`` forms always return one row
    and cannot trigger the zero-row fail path; they are discouraged.
    """
    check: dict[str, Any] = {
        "kind": "SQL-CHECK",
        "expr": expr,
        "passed": False,
        "result": None,
        "error": None,
    }
    try:
        conn = connect_read_only(db_path)
        try:
            row = run_check_query(conn, expr)
            if row is None:
                # HARD FAIL: zero rows — condition evaluated to false.
                check["error"] = "SQL-CHECK returned no rows — condition false"
            else:
                val = row[0]
                check["result"] = val
                check["passed"] = bool(val)
        finally:
            conn.close()
    except Exception as exc:
        check["error"] = str(exc)
    return check


# pytest's documented exit codes. 4 (usage error) and 5 (no tests collected) mean
# the check never reached the work: a renamed test, a typo in a node id, a file
# that moved. Reporting those as "exited with code N" — identical to 1, which means
# assertions genuinely failed — is what sent a real diagnosis down the wrong path
# on 2026-08-19: three TEST-CHECKs read as FAILED for delivered, merged, green work
# because the checkout did not contain the tests. A gate that cannot find its
# target is evidence about the gate, not about the work.
_PYTEST_EXIT_MEANING = {
    1: "tests ran and FAILED",
    2: "pytest was interrupted (Ctrl-C or internal error)",
    3: "internal pytest error",
    4: "pytest USAGE ERROR — the node id is wrong or the file does not exist here",
    5: "NO TESTS COLLECTED — nothing matched this node id in this checkout",
}
_UNADDRESSED_EXITS = frozenset({4, 5})


def _test_check_failure_reason(code: int, *, is_pytest: bool) -> str:
    """Human-meaningful reason for a non-zero TEST-CHECK exit."""
    if not is_pytest:
        return f"TEST-CHECK command exited with code {code}"
    meaning = _PYTEST_EXIT_MEANING.get(code)
    if meaning is None:
        return f"TEST-CHECK exited with code {code}"
    if code in _UNADDRESSED_EXITS:
        return (
            f"TEST-CHECK could not run: {meaning} (exit {code}). This is NOT a test "
            "failure — the check is misaddressed, or this checkout does not contain "
            "the delivered work. Verify from the branch/commit where the work landed, "
            "or repoint the acceptance criterion."
        )
    return f"TEST-CHECK failed: {meaning} (exit {code})"


def cmd_argv(expr: str) -> tuple[bool, list[str], str | None, str]:
    """Parse the ``cmd:`` form of a TEST-CHECK. One definition, two users.

    Returns ``(is_cmd, argv, problem, detail)``. ``is_cmd`` is False for an ordinary
    pytest node id, and then ``argv`` is empty and the caller builds its own. ``problem``
    is ``"unparseable"`` or ``"empty"`` when the expression IS the cmd form but names
    nothing runnable.

    ADMISSION AND THE EXECUTOR MUST AGREE ABOUT WHAT THIS FORM IS, and they did not.
    `unrunnable_target` read the token after ``TEST-CHECK:`` as a path, captured the
    literal ``cmd:``, and refused the task for naming a file that does not exist -- so
    the one branch here that lets a non-Python repo say how it is verified could not be
    reached by anything filed through the guarded door. A predicate restated in two
    places is a predicate that will disagree with itself; this is imported by both.

    POSIX splitting on every platform: realistic test commands (`pytest platform/tests`,
    `npm test`, `go test ./...`) carry no backslash paths or spaced args, so they parse
    identically everywhere and quotes are stripped correctly -- unlike non-POSIX mode,
    which keeps the quote characters.
    """
    stripped = expr.strip()
    if stripped[:4].lower() != "cmd:":
        return False, [], None, ""
    raw = stripped[4:].strip()
    try:
        argv = shlex.split(raw)
    except ValueError as exc:
        return True, [], "unparseable", str(exc)
    if not argv:
        return True, [], "empty", ""
    return True, argv, None, ""


def _run_one_test_check(expr: str, project_root: Path | None = None) -> dict[str, Any]:
    """Run a TEST-CHECK in the work order's TARGET repo and gate on its exit code.

    The whole point of the gate is to prove the work runs in the repo where it was
    done, so the check executes with ``cwd=project_root`` (the WO's project's
    ``project_path``).  When ``project_root`` is None the current process directory is
    used — for a Dream-Studio-self WO that is the DS repo, so DS behaviour is
    unchanged.

    Three ways a check is run:

    - **pytest node-id** (default, e.g. ``tests/unit/test_x.py::test_y``): run via
      ``sys.executable -m pytest`` — the current interpreter.  Correct for DS-self and
      for external repos that share this interpreter's environment.  Used when
      ``project_root`` is None, and when the project declares no runner or declares pytest.
    - **the project's declared runner**: when ``project_root`` is given and its
      ``.dream-studio/standards.yml`` declares a non-pytest ``test.command`` with a
      ``test.with_target`` template, a bare target (not ``cmd:``) is run with that template
      (``{target}`` replaced) — see ``core.projects.standards.targeted_command``.  A project
      that declares a non-pytest ``test.command`` and NO ``with_target`` is refused, not
      run with pytest.  This is why every caller must pass the work order's project root:
      without it the declared runner is invisible and pytest runs instead.
    - **``cmd: <command>``**: run the target repo's OWN test command verbatim
      (``cmd: pytest platform/tests``, ``cmd: npm test``, ``cmd: go test ./...``) as an
      argv list (``shlex``-split, no shell).  This is how a non-pytest / separate-env
      external repo declares how DS should verify it.

    No ``shell=True`` — Windows-safe.  Returns {kind, expr, passed, result, error}.
    """
    check: dict[str, Any] = {
        "kind": "TEST-CHECK",
        "expr": expr,
        "passed": False,
        "result": None,
        "error": None,
        # Set True only when the check actually ran (see the note at the exit-code
        # handling below). Present on every result so a consumer never has to guess
        # whether execution happened.
        "executed": False,
        # WHO ran it. WO-SEPARATE-TEST-RUNNER shipped the rule "tests and evals are always
        # run by a different agent than the one that authored them" as skill text and made
        # every result record WHETHER it ran -- but nothing recorded WHO, so an
        # author-run suite was indistinguishable from an independent runner's report in
        # every stored artifact. A check CAN observe it once the identity is written down;
        # this is that half. The comparison against the AUTHOR's identity is still owed
        # (task events carry session_id=None), so canonical/rules.yml registers the rule as
        # guidance, with the gap in its `why`, until a runner-versus-author check exists.
        "runner": _runner_identity(),
    }

    # cwd = the WO's target repo (falls back to the current process dir = DS repo).
    cwd = str(project_root) if project_root else None

    stripped = expr.strip()
    is_cmd, argv, problem, problem_detail = cmd_argv(stripped)
    if is_cmd:
        if problem == "unparseable":
            raw = stripped[4:].strip()
            check["error"] = f"TEST-CHECK cmd: unparseable command {raw!r} — {problem_detail}"
            check["not_executed_reason"] = "the command could not be parsed into argv"
            return check
        if problem == "empty":
            check["error"] = "TEST-CHECK cmd: empty command"
            check["not_executed_reason"] = "the command was empty"
            return check
    else:
        # THE PROJECT'S OWN RUNNER, WHEN IT DECLARED ONE. Defaulting to pytest in a repo
        # that does not use it produced a check that failed and blamed the CRITERION:
        # measured on a JS project carrying a real src/foo.test.js, the result read
        # "the node id is wrong or the file does not exist here" about a file that does
        # exist. A reviewer reading that learns something false about the work.
        _targeted, _refusal = targeted_command(project_root, stripped)
        if _refusal:
            check["error"] = f"TEST-CHECK could not run: {_refusal}"
            check["not_executed_reason"] = _refusal
            return check
        if _targeted:
            try:
                argv = shlex.split(_targeted)
            except ValueError as exc:
                check["error"] = (
                    f"TEST-CHECK with_target is unparseable: {_targeted!r} \u2014 {exc}"
                )
                check["not_executed_reason"] = "the project's with_target could not be parsed"
                return check
        else:
            argv = [sys.executable, "-m", "pytest", stripped, "-q", "--tb=short", "--no-header"]

    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_TEST_CHECK_TIMEOUT,
            cwd=cwd,
        )
        stdout = (result.stdout or "") + (result.stderr or "")
        check["result"] = stdout[:2000]
        check["passed"] = result.returncode == 0
        check["exit_code"] = result.returncode
        # WO-SEPARATE-TEST-RUNNER: how the claim was established, structured rather
        # than left to prose. A grader that could not execute pytest said so in its
        # summary on 2026-08-20 ("running pytest was denied by the sandbox, so the
        # tests are not confirmed green by execution") — a verdict resting on a code
        # read is materially weaker than one resting on execution, and downstream the
        # two were indistinguishable. `executed` makes them distinguishable, and the
        # substrate sets it: the gate runs the check itself, so this is not the
        # author's claim about their own work.
        check["executed"] = True
        if result.returncode != 0:
            check["error"] = _test_check_failure_reason(result.returncode, is_pytest=not is_cmd)
            # MISADDRESSED IS NOT FAILED (WO-VERIFY-GRADES-DELIVERY): a check whose
            # target does not exist says nothing about the work, so it must not be
            # reported as though the work failed. Marked separately from a genuine
            # assertion failure so callers can tell "the gate is pointed at the
            # wrong thing" from "the work is wrong".
            check["unaddressed"] = result.returncode in _UNADDRESSED_EXITS and not is_cmd
    except subprocess.TimeoutExpired:
        check["error"] = f"TEST-CHECK timed out after {_TEST_CHECK_TIMEOUT}s"
        check["executed"] = False
        check["not_executed_reason"] = "timed out before producing a verdict"
    except FileNotFoundError as exc:
        check["error"] = f"TEST-CHECK command not found (cwd={cwd or '.'}) — {exc}"
        check["executed"] = False
        check["not_executed_reason"] = "the command does not exist here"
    except Exception as exc:
        # executed is re-forced rather than left to the default: it is set True the
        # moment subprocess.run returns, so a future edit that raises after that point
        # must not leave a verdict-less result claiming execution.
        check["error"] = str(exc)
        check["executed"] = False
        check["not_executed_reason"] = f"{type(exc).__name__} before the check produced a verdict"
    return check


def _emit_validation_result_event(check: dict[str, Any]) -> None:
    """WO-VALIDATION-CAPTURE: emit one validation.result_recorded canonical event
    to the spool for an executable check outcome, so the validations read over
    events_fact (validation.result_recorded) has a source.

    Best-effort and non-fatal — a telemetry failure must never break a check run
    or a work-order close. payload carries validation_type + status/outcome_status
    (events_fact derives status from $.status and outcome from $.outcome_status;
    the validations rollup reads $.validation_type). Distinct from
    event.validation.failed (schema-rejected events — ingestion health).
    """
    try:
        from canonical.events.envelope import CanonicalEventEnvelope
        import emitters.shared.spool_writer as _sw

        status = "passed" if check.get("passed") else "failed"
        summary = check.get("error") or (str(check.get("result") or "")[:500]) or None
        _sw.write_envelopes(
            [
                CanonicalEventEnvelope(
                    event_type="validation.result_recorded",
                    session_id=None,
                    payload={
                        "validation_type": check.get("kind"),
                        "status": status,
                        "outcome_status": status,
                        "command": check.get("expr"),
                        "summary": summary,
                    },
                    project_id=None,
                    trace={"domain": "telemetry"},
                    confidence="exact",
                )
            ]
        )
    except Exception:
        pass


def resolve_project_root(work_order_id: str, db_path: Path) -> Path | None:
    """The single repo a work order's work targets — its project's primary code root.

    This is what makes the executable-check gate verify the RIGHT repo: an external
    project's WO runs its TEST-CHECKs in that project's own repo, not the Dream Studio
    repo. Returns None when nothing resolves, and callers fall back to the current
    process directory (the DS repo for a DS-self WO).

    NOW DELEGATES to ``resolve_project_roots`` (WO-MULTIROOT-REVIEW), which is what makes
    a container project work at all. The old body read ``project_path`` and returned it
    if it was a directory — so Fulcrum, whose declared path is a working folder holding
    six repos and no ``.git`` of its own, resolved to a path with no commits, and all 28
    of its work orders were graded with no code in front of the reviewer.

    Single-repo projects are unaffected: a declared path that IS a repo resolves to
    itself, exactly as before. A container now resolves to its first discovered repo
    instead of to a folder git cannot read — a strictly better answer for every existing
    caller, and the multi-root callers use ``resolve_project_roots`` directly.
    """
    from core.work_orders.project_roots import resolve_project_roots

    return resolve_project_roots(work_order_id, db_path).primary


# WO-MULTIROOT-REVIEW task 4: where did this check actually run?
#
# With one root the answer was implicit. With several -- Fulcrum resolves to 6
# repositories -- a failing TEST-CHECK cannot be located without it: "1 failed" says
# nothing about which repository to open.
#
# The value differs by kind, and stamping project_root on both would be a
# convenient lie. A TEST-CHECK runs in a repo; a SQL-CHECK runs against the authority
# database, which is not a root at all. Each says what is true of itself.
def _execution_context(kind: str, project_root: Path | None, db_path: Path) -> str:
    """Return a human-readable statement of where a check of this kind executed."""
    if kind == "TEST-CHECK":
        if project_root is None:
            return (
                "the current process directory (the Dream Studio repo) -- no project "
                "root was resolved, so this did NOT run in the work order's own repo"
            )
        return str(project_root)
    if kind == "SQL-CHECK":
        return f"the authority database at {db_path} (not a repository root)"
    return "unknown -- the check kind was not recognised, so nothing was executed"


def _runner_identity() -> dict[str, str]:
    """Who is running this check, as far as the process can honestly say.

    ``session`` is the adapter session that invoked the run -- the field that makes an
    author-run suite distinguishable from an independent runner's. It is "unknown" when the
    environment does not carry one (a bare pytest run, CI), and "unknown" is recorded rather
    than omitted: an absent field reads as "nobody asked", while an explicit unknown reads
    as "asked, and the answer was not available", which is the distinction every other
    honesty fix in this module turns on.
    """
    import os
    import socket

    from core.work_orders.run_identity import current_run

    return {
        # The harness-assigned run id (core.work_orders.run_identity): the field the author
        # set is compared against. "unknown" outside any launched run.
        "run": current_run(),
        "session": os.environ.get("CLAUDE_SESSION_ID") or "unknown",
        "adapter": os.environ.get("DS_ADAPTER_ID") or "unknown",
        "host": socket.gethostname() or "unknown",
        "pid": str(os.getpid()),
    }


def check_lines(task: dict[str, Any]) -> list[tuple[str, str]]:
    """``(KIND-CHECK, expression)`` for every executable-check line in a task's criteria.

    Pure parsing: nothing is run. Applied through ``check_token`` rather than matched here,
    so the coverage report in core/gates/deterministic_evidence.py cannot strip differently
    than the module that runs the checks -- and so the non-executing preview below reads
    exactly the lines the executing path would have run.
    """
    found: list[tuple[str, str]] = []
    for raw_line in (task.get("acceptance_criteria", "") or "").splitlines():
        token_match = check_token(raw_line)
        if token_match is None:
            continue
        found.append((token_match.group(1).upper(), token_match.group(2).strip()))
    return found


def run_executable_checks(
    tasks: list[dict[str, Any]],
    db_path: Path,
    project_root: Path | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Execute all executable checks (SQL-CHECK / TEST-CHECK) across tasks.

    Iterates every task's ``acceptance_criteria`` field.  Lines that start with a
    recognised ``*-CHECK:`` prefix are dispatched to the appropriate runner.  Lines
    with an unrecognised ``*-CHECK:`` token (e.g. ``UNKNOWN-CHECK:``) are recorded as
    **failed** (fail-closed).  Lines without any ``*-CHECK:`` token are ignored.

    Returns a mapping of ``task_title -> list[{kind, expr, passed, result, error}]``.
    Only tasks that have at least one executable check line produce an entry.

    :param tasks: list of task dicts with ``title`` and ``acceptance_criteria`` keys.
    :param db_path: path to the authority SQLite DB (used by SQL-CHECK).
    :param project_root: the WO's target repo — TEST-CHECKs run with this as ``cwd`` so
        verification happens in the repo where the work was done (resolve it with
        ``resolve_project_root``).  None runs in the current process dir (the DS repo).
    """

    results: dict[str, list[dict[str, Any]]] = {}

    for task in tasks:
        checks: list[dict[str, Any]] = []

        for token, expr in check_lines(task):
            if token == "SQL-CHECK":
                check = _run_one_sql_check(expr, db_path)
            elif token == "TEST-CHECK":
                check = _run_one_test_check(expr, project_root)
            else:
                # Unknown *-CHECK token — fail-closed.
                check = {
                    "kind": token,
                    "expr": expr,
                    "passed": False,
                    "result": None,
                    "error": f"Unknown check kind: {token!r} — fail-closed",
                }

            # WO-MULTIROOT-REVIEW task 4: stamped HERE, once, rather than in each of the
            # three runners — one site cannot drift out of agreement with itself.
            check["ran_in"] = _execution_context(
                str(check.get("kind", token)), project_root, db_path
            )
            checks.append(check)

        if checks:
            results[task["title"]] = checks

    # WO-VALIDATION-CAPTURE: capture each check outcome as a validation.result_recorded
    # canonical event (best-effort) so the validations analytics have a real source.
    for task_checks in results.values():
        for check in task_checks:
            _emit_validation_result_event(check)

    return results


#: The check kinds the non-executing preview does not run, and why. A TEST-CHECK starts a
#: subprocess. A SQL-CHECK does not, and is still not
#: run: its text is authored by whoever added the task (work_order:add_task), and the preview
#: is open to every client, so evaluating it would hand a read-only caller one bit per call
#: about any table in the authority, past the curated read tools.
_NOT_RUN_KINDS = {
    "TEST-CHECK": "it runs a command as a subprocess in the project's repository",
    "SQL-CHECK": "its query is authored by whoever added the task, and the preview does not"
    " evaluate authored queries for a caller that may hold no capability",
}


def preview_executable_checks(
    tasks: list[dict[str, Any]], db_path: Path
) -> dict[str, list[dict[str, Any]]]:
    """``run_executable_checks`` without running any check.

    The same mapping, ``task_title -> [check, ...]``, built from the same parsed lines, but:

    - SQL-CHECK and TEST-CHECK are NOT run. Each comes back as ``{"passed": None,
      "executed": False, "not_run": True, "not_run_reason": ...}`` -- ``passed`` is None and
      not False because nothing was learned about the work, and not True because nothing
      was proved. A caller that reads only ``passed`` sees a falsy value, never a pass.
    - An unrecognised ``*-CHECK:`` token fails closed exactly as it does when executing; no
      execution is needed to refuse it.
    - NO ``validation.result_recorded`` event is emitted. That event records an execution
      outcome, and none happened.
    """
    results: dict[str, list[dict[str, Any]]] = {}
    for task in tasks:
        checks: list[dict[str, Any]] = []
        for token, expr in check_lines(task):
            if token in _NOT_RUN_KINDS:
                check = {
                    "kind": token,
                    "expr": expr,
                    "passed": None,
                    "result": None,
                    "error": None,
                    "executed": False,
                    "not_run": True,
                    "not_run_reason": (
                        f"{token} not run in a non-executing preview: {_NOT_RUN_KINDS[token]}"
                    ),
                }
            else:
                check = {
                    "kind": token,
                    "expr": expr,
                    "passed": False,
                    "result": None,
                    "error": f"Unknown check kind: {token!r} — fail-closed",
                }
            checks.append(check)
        if checks:
            results[task["title"]] = checks
    return results


def record_test_execution(
    tasks: list[dict[str, Any]],
    ac_results: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Did this verdict's certification rest on RUNNING tests, or on reading code?

    NOT named ``test_*`` — pytest collects any module-level ``test_``-prefixed
    callable it imports, and the first name here (``test_execution_record``) was
    collected as a test case erroring with "fixture 'tasks' not found". Found by the
    independent runner, not by the author.

    WO-SEPARATE-TEST-RUNNER. A grader on 2026-08-20 reported honestly that "running
    pytest was denied by the sandbox, so the tests are not confirmed green by
    execution" — a real distinction that lived only in prose, so downstream a verdict
    backed by execution and one backed by a code read were identical. Merge happens
    BEFORE close, so the close-time ``all_tests_pass`` execution comes too late to
    inform the merge; the merge reader needs this fact from the verdict itself.

    Counting registered checks needs no execution — it is a read of the acceptance
    criteria already loaded — so this is honest on every verify path, including the
    ones that do not run the checks.

    ``basis`` is one of:

    - ``executed``          — a TEST-CHECK actually ran during this verify
    - ``not_run_at_verify`` — TEST-CHECKs are registered but this path did not run them
      (close's ``all_tests_pass`` will; the verdict itself is not execution-backed)
    - ``none_registered``   — the work order declares no TEST-CHECK at all, so no
      verdict on it can rest on execution
    """
    import re as _re

    registered = 0
    for task in tasks:
        for raw_line in (task.get("acceptance_criteria", "") or "").splitlines():
            if _re.match(r"^\s*TEST-CHECK:", raw_line, _re.IGNORECASE):
                registered += 1

    executed = passed = 0
    unexecuted: list[dict[str, str]] = []
    for task_checks in (ac_results or {}).values():
        for check in task_checks:
            if check.get("kind") != "TEST-CHECK":
                continue
            if not check.get("executed"):
                # WHICH checks did not run, and WHY. `basis` said that some had not; it
                # could not say which, so a reader could not tell an approval denied by a
                # sandbox from a runner that was never invoked. The per-check
                # `not_executed_reason` already existed and nothing aggregated it: a
                # grader on 2026-09-07 ended its verdict "the pytest run was denied
                # approval, so pass/fail for the TEST-CHECK criteria is unverified", and
                # that fact lived only in its trailing prose while the verdict rendered
                # as an ordinary graded one.
                unexecuted.append(
                    {
                        "expr": str(check.get("expr") or "")[:200],
                        "reason": str(check.get("not_executed_reason") or "no reason recorded"),
                    }
                )
                continue
            executed += 1
            if check.get("passed"):
                passed += 1

    if registered == 0:
        basis = "none_registered"
    elif executed:
        basis = "executed"
    else:
        basis = "not_run_at_verify"
    return {
        "registered": registered,
        "executed": executed,
        "passed": passed,
        "basis": basis,
        "unexecuted": unexecuted,
    }
