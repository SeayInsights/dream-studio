# Work Order Authoring Guide

## Task Acceptance Criteria

Each task description should include a clear **Acceptance** clause: a statement of what the operator
observes or can verify when the task is done correctly.

Example:
```
Build POST /api/auth/login in src/routes/auth.py.
Acceptance: operator can curl the endpoint and receive a signed JWT on valid credentials, 401 on invalid.
```

---

## SQL-CHECK Convention

For tasks whose AC can be verified by querying the authority database, use the `SQL-CHECK:` inline
check. The completion grader executes these queries before analyzing the diff and treats the results
as ground truth — a failing SQL-CHECK overrides diff inference.

### Format

Add one or more lines to the task's `acceptance_criteria` field, each starting with `SQL-CHECK:`:

```
SQL-CHECK: <SELECT statement>
```

The check **passes** if the query returns at least one row with a truthy first-column value
(e.g. `COUNT(*) > 0`, `1`, a non-null string). It **fails** on zero, null, no rows, or any
query error.

A SQL-CHECK reads the authority database and nothing else, so it is **refused** (the check
fails with a reason naming the rule) when it is an `ATTACH`, a `DETACH`, a `VACUUM INTO`
(which SQLite treats as an `ATTACH`), or a `PRAGMA` statement. The table-valued function form
(`SELECT ... FROM pragma_table_info('t')`, shown below) is allowed.

A check is also one read-only `SELECT` statement and nothing else: `CREATE` (a `TEMP` table or
view included), `INSERT`, `UPDATE`, `DELETE`, `DROP`, `ALTER`, `ANALYZE`, `REINDEX`, `BEGIN`,
`COMMIT`, `ROLLBACK`, `SAVEPOINT` and `RELEASE` are refused too. The checks of a task run one
after another on one connection, so a check that left a temp table or an open transaction
behind would change what the next check sees. A `WITH ... SELECT`, `VALUES`, a subquery and the
`json_*` and `pragma_*` functions are all still a `SELECT`. The Python and Rust runners apply
the same rule and give the same verdict. They give the same refusal text too, with one
exception: a write to an FTS virtual table (`DELETE FROM <fts table>`) is refused by both, but
connecting an FTS table prepares `PRAGMA data_version`, and whether SQLite does that before or
after the `DELETE` depends on its version, so the text may be "a check is one read-only SELECT
statement" on one runner and "PRAGMA statements are not allowed" on the other.

Every action of the statement is judged, not only its first. The one thing allowed that is not
a bare read: a `SELECT` may make a virtual table module write the shadow tables it owns (SQLite's
rtree does, for `SELECT count(*) FROM <rtree table>` and for `pragma_integrity_check` on a
database that has one). That is accepted when the statement starts as a `SELECT` and the table
written is a shadow table of a virtual table the schema declares: `<virtual table>_<suffix>`,
where the suffix is one SQLite creates for that table's module (`node`, `rowid`, `parent` for
rtree; `data`, `idx`, `content`, `docsize`, `config` for fts5; `content`, `segments`, `segdir`
for fts3; those and `docsize`, `stat` for fts4). A module not named here (`fts5vocab`,
`dbstat`, one of your own) has no shadow table a read may write. A second virtual table whose name only starts with the
first's (`rt` and `rt_aux`) is not a shadow table of it. A write to any other table is refused
wherever it occurs in the statement.

### Examples

```
# Task was completed if a row now exists:
SQL-CHECK: SELECT COUNT(*) FROM business_work_orders WHERE title LIKE 'WO-FOO%'

# Task was completed if a column was added (check via the pragma_table_info() function):
SQL-CHECK: SELECT COUNT(*) FROM pragma_table_info('business_tasks') WHERE name='acceptance_criteria'

# Task was completed if status transitioned:
SQL-CHECK: SELECT COUNT(*) FROM business_work_orders WHERE work_order_id='<id>' AND status='done'
```

### When to use

Use SQL-CHECK when the task's outcome is a database state change that is:
- Not reliably visible in a git diff (e.g. a row inserted by a migration, a column added)
- A known stable query that will not break if schema evolves around it

Do **not** use SQL-CHECK for:
- Behavioral/UX checks (use Acceptance: clauses instead)
- Checks that require production data not present in a test DB
- Queries that are only valid in a specific environment

### How the grader uses SQL-CHECK results

When `verify_work_order` runs, it executes all SQL-CHECK lines read-only against the authority DB
before spawning the completion grader. The results are injected into the task list as:

```
SQL-CHECK RESULT: PASS (result=1)
SQL-CHECK RESULT: FAIL (result=0)
SQL-CHECK RESULT: FAIL (error: no such table: ...)
```

A `FAIL` result forces the grader to return verdict `"missing"` for that task regardless of the
diff. A `PASS` result is strong evidence of completion but does not prevent `"partial"` if other
evidence is thin.
