//! The rollback runner against the shipped reverse files.
//!
//! Python has no runner for `core/event_store/migrations/rollback/*.sql`, so the reference for
//! "what the files do" is Python's own `split_statements` executing them, newest first, with
//! `sqlite3` on a database `bootstrap_database` migrated (`python_reverts`). The parity test
//! seeds one such database, copies it, reverts one copy with Python and one with the port, and
//! compares every `sqlite_master` row and every row of every table. Skipped, with a message,
//! when no Python that can import `core` is found (`DS_PYTHON` selects one).
//!
//! The Python-free tests carry the rest: each reverse file, applied from the head down, leaves
//! the schema a fresh database migrated to the version below it has; and every refusal leaves
//! the database untouched.

use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

use ds_store::{
    applied_schema_version, bootstrap_database, plan_rollback, rollback_to, schema_dump,
    target_for_steps, StoreError,
};
use rusqlite::{Connection, OpenFlags};

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .expect("repo root")
}

fn migrations() -> PathBuf {
    repo_root().join("core/event_store/migrations")
}

const HEAD: i64 = 163;
/// The first version that has a reverse file.
const FIRST_REVERSIBLE: i64 = 154;

fn migrated(dir: &Path, name: &str, version: i64) -> PathBuf {
    let db = dir.join(name);
    bootstrap_database(&db, &migrations(), Some(version)).unwrap();
    db
}

fn open(db: &Path) -> Connection {
    let conn = Connection::open(db).unwrap();
    conn.pragma_update(None, "foreign_keys", "ON").unwrap();
    conn
}

fn versions(conn: &Connection) -> Vec<i64> {
    let mut stmt = conn
        .prepare("SELECT version FROM _schema_version ORDER BY version")
        .unwrap();
    let rows = stmt.query_map([], |r| r.get::<_, i64>(0)).unwrap();
    rows.map(|r| r.unwrap()).collect()
}

/// Every schema object with its SQL, quoting and whitespace normalised: SQLite writes a
/// renamed table's name in quotes into the stored SQL, which changes the text and nothing else.
fn normalised_schema(conn: &Connection) -> BTreeMap<(String, String), (String, String)> {
    schema_dump(conn)
        .unwrap()
        .into_iter()
        .map(|o| {
            let sql = o.sql.unwrap_or_default().replace('"', "");
            let sql = sql.split_whitespace().collect::<Vec<_>>().join(" ");
            ((o.kind, o.name), (o.tbl_name, sql))
        })
        .collect()
}

fn columns(conn: &Connection) -> BTreeMap<String, Vec<String>> {
    let tables: Vec<String> = schema_dump(conn)
        .unwrap()
        .into_iter()
        .filter(|o| o.kind == "table")
        .map(|o| o.name)
        .collect();
    tables
        .into_iter()
        .map(|t| {
            let mut stmt = conn
                .prepare(&format!("PRAGMA table_info(\"{t}\")"))
                .unwrap();
            let cols = stmt
                .query_map([], |r| {
                    Ok(format!(
                        "{}:{}:{}:{:?}:{}",
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                        r.get::<_, i64>(3)?,
                        r.get::<_, Option<String>>(4)?,
                        r.get::<_, i64>(5)?
                    ))
                })
                .unwrap()
                .map(|c| c.unwrap())
                .collect();
            (t, cols)
        })
        .collect()
}

fn assert_same_schema(got: &Connection, want: &Connection, what: &str) {
    let (g, w) = (normalised_schema(got), normalised_schema(want));
    let missing: Vec<_> = w.keys().filter(|k| !g.contains_key(*k)).collect();
    let extra: Vec<_> = g.keys().filter(|k| !w.contains_key(*k)).collect();
    let changed: Vec<_> = g
        .keys()
        .filter(|k| w.get(*k).is_some_and(|v| v != &g[*k]))
        .collect();
    assert!(
        missing.is_empty() && extra.is_empty() && changed.is_empty(),
        "{what}: missing {missing:?}, extra {extra:?}, changed {changed:?}"
    );
    assert_eq!(columns(got), columns(want), "{what}: columns differ");
}

// ---- the shipped files, Python-free ------------------------------------------------------------

#[test]
fn every_reverse_file_restores_the_schema_of_the_version_below() {
    let dir = tempfile::tempdir().unwrap();
    for version in (FIRST_REVERSIBLE..=HEAD).rev() {
        let db = migrated(dir.path(), &format!("at{version}.db"), version);
        let conn = open(&db);
        let report = rollback_to(&conn, &migrations(), version - 1).unwrap();
        assert_eq!(report.from_version, version);
        assert_eq!(report.to_version, version - 1);
        assert_eq!(report.reverted.len(), 1);
        assert_eq!(report.reverted[0].version, version);

        let below = migrated(dir.path(), &format!("below{version}.db"), version - 1);
        assert_same_schema(&conn, &open(&below), &format!("reverting {version}"));
        assert_eq!(
            versions(&conn),
            versions(&open(&below)),
            "versions after {version}"
        );
    }
}

#[test]
fn the_whole_chain_reverts_from_the_head_in_one_run() {
    let dir = tempfile::tempdir().unwrap();
    let db = migrated(dir.path(), "head.db", HEAD);
    let conn = open(&db);
    let report = rollback_to(&conn, &migrations(), FIRST_REVERSIBLE - 1).unwrap();
    let order: Vec<i64> = report.reverted.iter().map(|r| r.version).collect();
    assert_eq!(order, (FIRST_REVERSIBLE..=HEAD).rev().collect::<Vec<_>>());
    assert_eq!(report.from_version, HEAD);
    assert_eq!(report.to_version, FIRST_REVERSIBLE - 1);
    assert_eq!(applied_schema_version(&conn), FIRST_REVERSIBLE - 1);

    let want = migrated(dir.path(), "want.db", FIRST_REVERSIBLE - 1);
    assert_same_schema(&conn, &open(&want), "head to 153");
    assert_eq!(versions(&conn), versions(&open(&want)));
}

#[test]
fn rolling_back_then_migrating_again_reaches_the_head_schema() {
    let dir = tempfile::tempdir().unwrap();
    let db = migrated(dir.path(), "round.db", HEAD);
    {
        let conn = open(&db);
        rollback_to(&conn, &migrations(), 158).unwrap();
    }
    assert_eq!(bootstrap_database(&db, &migrations(), None).unwrap(), HEAD);
    let fresh = migrated(dir.path(), "fresh.db", HEAD);
    assert_same_schema(&open(&db), &open(&fresh), "round trip");
}

fn steps(conn: &Connection, n: usize) -> Result<ds_store::RollbackReport, StoreError> {
    rollback_to(conn, &migrations(), target_for_steps(conn, n)?)
}

#[test]
fn steps_revert_the_newest_n() {
    let dir = tempfile::tempdir().unwrap();
    let db = migrated(dir.path(), "steps.db", HEAD);
    let conn = open(&db);
    assert!(steps(&conn, 0).unwrap().reverted.is_empty());
    assert_eq!(applied_schema_version(&conn), HEAD);
    let report = steps(&conn, 3).unwrap();
    let order: Vec<i64> = report.reverted.iter().map(|r| r.version).collect();
    assert_eq!(order, vec![163, 162, 161]);
    assert_eq!(applied_schema_version(&conn), 160);
    // More steps than there are reverse files is a refusal, and changes nothing.
    assert!(matches!(steps(&conn, 500), Err(StoreError::NoRollback(_))));
    assert_eq!(applied_schema_version(&conn), 160);
}

#[test]
fn a_target_at_the_current_version_is_a_no_op_and_a_newer_one_is_refused() {
    let dir = tempfile::tempdir().unwrap();
    let db = migrated(dir.path(), "noop.db", 160);
    let conn = open(&db);
    let before = normalised_schema(&conn);
    assert!(rollback_to(&conn, &migrations(), 160)
        .unwrap()
        .reverted
        .is_empty());
    assert!(matches!(
        rollback_to(&conn, &migrations(), 161),
        Err(StoreError::BadRollbackTarget { target: 161, .. })
    ));
    assert!(matches!(
        rollback_to(&conn, &migrations(), -1),
        Err(StoreError::BadRollbackTarget { .. })
    ));
    assert_eq!(normalised_schema(&conn), before);
}

#[test]
fn a_rollback_past_the_first_reverse_file_is_refused_and_changes_nothing() {
    let dir = tempfile::tempdir().unwrap();
    let db = migrated(dir.path(), "past.db", HEAD);
    let conn = open(&db);
    let before = normalised_schema(&conn);
    let err = rollback_to(&conn, &migrations(), 150).unwrap_err();
    assert!(
        matches!(&err, StoreError::NoRollback(v) if *v == vec![153, 152, 151]),
        "{err}"
    );
    assert_eq!(normalised_schema(&conn), before);
    assert_eq!(applied_schema_version(&conn), HEAD);
    // The plan is the same check without a transaction.
    assert!(plan_rollback(&conn, &migrations(), 150).is_err());
    assert_eq!(plan_rollback(&conn, &migrations(), 162).unwrap().len(), 1);
}

// ---- refusals and atomicity on small, controlled migration sets -------------------------------

struct Set {
    dir: tempfile::TempDir,
}

impl Set {
    fn new() -> Self {
        let dir = tempfile::tempdir().unwrap();
        fs::create_dir_all(dir.path().join("rollback")).unwrap();
        Set { dir }
    }
    fn forward(&self, name: &str, sql: &str) {
        fs::write(self.dir.path().join(name), sql).unwrap();
    }
    fn reverse(&self, name: &str, sql: &str) {
        fs::write(self.dir.path().join("rollback").join(name), sql).unwrap();
    }
    fn path(&self) -> &Path {
        self.dir.path()
    }
    fn database(&self) -> Connection {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        ds_store::run_migrations(&conn, self.path(), None).unwrap();
        conn
    }
}

fn three() -> Set {
    let s = Set::new();
    s.forward("001_a.sql", "CREATE TABLE a (x INT);");
    s.forward("002_b.sql", "CREATE TABLE b (x INT);");
    s.forward("003_c.sql", "CREATE TABLE c (x INT);");
    s.reverse("002_b.sql", "DROP TABLE b;");
    s.reverse("003_c.sql", "DROP TABLE c;");
    s
}

fn has_table(conn: &Connection, name: &str) -> bool {
    conn.query_row(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?1",
        [name],
        |r| r.get::<_, i64>(0),
    )
    .unwrap()
        == 1
}

#[test]
fn the_runner_reverts_newest_first_and_deletes_the_version_rows() {
    let s = three();
    let conn = s.database();
    let report = rollback_to(&conn, s.path(), 1).unwrap();
    assert_eq!(
        report
            .reverted
            .iter()
            .map(|r| r.version)
            .collect::<Vec<_>>(),
        vec![3, 2]
    );
    assert_eq!(report.reverted[0].file, "003_c.sql");
    assert_eq!(versions(&conn), vec![1]);
    assert!(has_table(&conn, "a") && !has_table(&conn, "b") && !has_table(&conn, "c"));
}

#[test]
fn the_order_matters_when_a_later_reverse_depends_on_an_earlier_one() {
    let s = Set::new();
    s.forward("001_a.sql", "CREATE TABLE a (x INT);");
    s.forward("002_b.sql", "ALTER TABLE a ADD COLUMN y INT;");
    s.forward("003_c.sql", "CREATE INDEX a_y ON a(y);");
    s.reverse("002_b.sql", "ALTER TABLE a DROP COLUMN y;");
    s.reverse("003_c.sql", "DROP INDEX a_y;");
    let conn = s.database();
    // Newest first drops the index, then the column; the reverse order would fail on 002.
    rollback_to(&conn, s.path(), 1).unwrap();
    assert_eq!(versions(&conn), vec![1]);
}

#[test]
fn a_failing_file_undoes_the_whole_run() {
    let s = three();
    s.reverse("002_b.sql", "DROP TABLE b;\nDROP TABLE no_such_table;");
    let conn = s.database();
    conn.execute("INSERT INTO c VALUES (7)", []).unwrap();
    let err = rollback_to(&conn, s.path(), 1).unwrap_err();
    assert!(
        matches!(err, StoreError::Statement { version: 2, .. }),
        "{err}"
    );
    // 003 had been reverted when 002 failed: it is back, with its row, and so is 002's table.
    assert_eq!(versions(&conn), vec![1, 2, 3]);
    assert!(has_table(&conn, "b") && has_table(&conn, "c"));
    let rows: i64 = conn.query_row("SELECT x FROM c", [], |r| r.get(0)).unwrap();
    assert_eq!(rows, 7);
    // The connection is usable afterwards: no transaction was left open.
    conn.execute("INSERT INTO c VALUES (8)", []).unwrap();
}

#[test]
fn a_missing_reverse_is_named_and_nothing_runs() {
    let s = three();
    let conn = s.database();
    let err = rollback_to(&conn, s.path(), 0).unwrap_err();
    assert!(
        matches!(&err, StoreError::NoRollback(v) if *v == vec![1]),
        "{err}"
    );
    assert_eq!(versions(&conn), vec![1, 2, 3]);
    assert!(has_table(&conn, "b") && has_table(&conn, "c"));
}

#[test]
fn two_reverse_files_for_one_version_are_refused() {
    let s = three();
    s.reverse("003_other.sql", "DROP TABLE c;");
    let conn = s.database();
    assert!(matches!(
        rollback_to(&conn, s.path(), 2),
        Err(StoreError::AmbiguousRollback(3))
    ));
    assert_eq!(versions(&conn), vec![1, 2, 3]);
}

#[test]
fn a_database_newer_than_the_code_or_unknown_to_it_is_refused() {
    let s = three();
    let conn = s.database();
    conn.execute("INSERT INTO _schema_version VALUES (9, 'x')", [])
        .unwrap();
    assert!(matches!(
        rollback_to(&conn, s.path(), 2),
        Err(StoreError::NewerThanCode {
            current: 9,
            latest: 3
        })
    ));
    conn.execute("DELETE FROM _schema_version WHERE version = 9", [])
        .unwrap();

    // A version inside the range that no forward file explains.
    fs::remove_file(s.path().join("002_b.sql")).unwrap();
    assert!(matches!(
        rollback_to(&conn, s.path(), 1),
        Err(StoreError::UnknownVersions(v)) if v == vec![2]
    ));
    assert_eq!(versions(&conn), vec![1, 2, 3]);
}

#[test]
fn a_database_without_a_version_table_is_not_an_authority() {
    let s = three();
    let conn = Connection::open_in_memory().unwrap();
    conn.execute_batch("CREATE TABLE t (x)").unwrap();
    assert!(matches!(
        rollback_to(&conn, s.path(), 0),
        Err(StoreError::NotAnAuthority)
    ));
    assert!(!has_table(&conn, "_schema_version"));
}

#[test]
fn the_foreign_key_setting_is_the_runners_and_is_restored() {
    // The reverse file's own PRAGMA lines are skipped; enforcement is off for the run (the
    // rebuild below drops a parent that a child row still names) and back afterwards.
    let s = Set::new();
    s.forward(
        "001_a.sql",
        "CREATE TABLE p (id INTEGER PRIMARY KEY);\nCREATE TABLE ch (id INT, p INT REFERENCES p(id));",
    );
    s.forward("002_b.sql", "CREATE TABLE z (x INT);");
    s.reverse(
        "002_b.sql",
        "PRAGMA foreign_keys=ON;\nCREATE TABLE p2 (id INTEGER PRIMARY KEY);\nINSERT INTO p2 SELECT id FROM p;\nDROP TABLE p;\nALTER TABLE p2 RENAME TO p;\nDROP TABLE z;\nPRAGMA foreign_keys=OFF;",
    );
    let conn = s.database();
    conn.execute("INSERT INTO p VALUES (1)", []).unwrap();
    conn.execute("INSERT INTO ch VALUES (1, 1)", []).unwrap();
    rollback_to(&conn, s.path(), 1).unwrap();
    let on: i64 = conn
        .query_row("PRAGMA foreign_keys", [], |r| r.get(0))
        .unwrap();
    assert_eq!(on, 1, "setting restored to what it was");
    assert_eq!(versions(&conn), vec![1]);

    // And restored to off when it was off.
    let s2 = Set::new();
    s2.forward("001_a.sql", "CREATE TABLE a (x INT);");
    s2.forward("002_b.sql", "CREATE TABLE b (x INT);");
    s2.reverse("002_b.sql", "DROP TABLE b;");
    let conn2 = Connection::open_in_memory().unwrap();
    ds_store::run_migrations(&conn2, s2.path(), None).unwrap();
    conn2.pragma_update(None, "foreign_keys", "OFF").unwrap();
    rollback_to(&conn2, s2.path(), 1).unwrap();
    let off: i64 = conn2
        .query_row("PRAGMA foreign_keys", [], |r| r.get(0))
        .unwrap();
    assert_eq!(off, 0);
}

#[test]
fn a_rollback_that_creates_a_foreign_key_violation_is_not_committed() {
    let s = Set::new();
    s.forward(
        "001_a.sql",
        "CREATE TABLE p (id INTEGER PRIMARY KEY);\nCREATE TABLE ch (id INT, p INT REFERENCES p(id));",
    );
    s.forward("002_b.sql", "CREATE TABLE z (x INT);");
    // Deleting the parent row leaves the child pointing at nothing.
    s.reverse("002_b.sql", "DELETE FROM p;\nDROP TABLE z;");
    let conn = s.database();
    conn.execute("INSERT INTO p VALUES (1)", []).unwrap();
    conn.execute("INSERT INTO ch VALUES (1, 1)", []).unwrap();
    let err = rollback_to(&conn, s.path(), 1).unwrap_err();
    assert!(matches!(err, StoreError::ForeignKeyViolations(_)), "{err}");
    assert_eq!(versions(&conn), vec![1, 2]);
    assert!(has_table(&conn, "z"));
    let kept: i64 = conn
        .query_row("SELECT COUNT(*) FROM p", [], |r| r.get(0))
        .unwrap();
    assert_eq!(kept, 1);
}

#[test]
fn a_violation_that_was_already_there_does_not_block_a_rollback() {
    let s = Set::new();
    s.forward(
        "001_a.sql",
        "CREATE TABLE p (id INTEGER PRIMARY KEY);\nCREATE TABLE ch (id INT, p INT REFERENCES p(id));",
    );
    s.forward("002_b.sql", "CREATE TABLE z (x INT);");
    s.reverse("002_b.sql", "DROP TABLE z;");
    let conn = s.database();
    conn.pragma_update(None, "foreign_keys", "OFF").unwrap();
    conn.execute("INSERT INTO ch VALUES (1, 99)", []).unwrap();
    conn.pragma_update(None, "foreign_keys", "ON").unwrap();
    rollback_to(&conn, s.path(), 1).unwrap();
    assert_eq!(versions(&conn), vec![1]);
}

// ---- parity with Python executing the same files ------------------------------------------------

fn python() -> Option<String> {
    let candidates = std::env::var("DS_PYTHON")
        .ok()
        .into_iter()
        .chain(["python3", "python", "py"].map(String::from));
    candidates.into_iter().find(|exe| {
        Command::new(exe)
            .args([
                "-c",
                "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)",
            ])
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false)
    })
}

fn python_bootstrap(exe: &str, db: &Path) -> Result<(), String> {
    let code = "import sys; from pathlib import Path; \
                from core.config.sqlite_bootstrap import bootstrap_database; \
                bootstrap_database(Path(sys.argv[1]))";
    let out = Command::new(exe)
        .current_dir(repo_root())
        .env("PYTHONPATH", repo_root())
        .env("DREAM_STUDIO_CREATE_AUTHORITY", "1")
        .args(["-c", code])
        .arg(db)
        .output()
        .map_err(|e| e.to_string())?;
    if out.status.success() {
        Ok(())
    } else {
        Err(String::from_utf8_lossy(&out.stderr).into_owned())
    }
}

/// What the reverse files do in Python: every file above `target`, newest first, statement by
/// statement through `split_statements`, in autocommit with foreign keys on (as the files'
/// own PRAGMA lines assume), then the version row deleted.
fn python_reverts(exe: &str, db: &Path, target: i64) -> Result<(), String> {
    let code = r#"
import sys, sqlite3
from pathlib import Path
from core.config.sqlite_bootstrap import split_statements
db, target = sys.argv[1], int(sys.argv[2])
conn = sqlite3.connect(db, isolation_level=None)
conn.execute('PRAGMA foreign_keys=ON')
rb = Path('core/event_store/migrations/rollback')
files = sorted(rb.glob('[0-9]*.sql'), reverse=True)
for f in files:
    v = int(f.name.split('_')[0])
    if v <= target:
        continue
    for s in split_statements(f.read_text(encoding='utf-8')):
        conn.execute(s)
    conn.execute('DELETE FROM _schema_version WHERE version = ?', (v,))
conn.close()
"#;
    let out = Command::new(exe)
        .current_dir(repo_root())
        .env("PYTHONPATH", repo_root())
        .args(["-c", code])
        .arg(db)
        .arg(target.to_string())
        .output()
        .map_err(|e| e.to_string())?;
    if out.status.success() {
        Ok(())
    } else {
        Err(String::from_utf8_lossy(&out.stderr).into_owned())
    }
}

/// Rows the reverse files must carry through or drop, in tables they rebuild or alter.
fn seed(db: &Path) {
    let conn = open(db);
    conn.execute_batch(
        "INSERT INTO business_projects(project_id, name, status, created_at, updated_at, client_id)
            SELECT 'p1', 'one', 'active', 't', 't', client_id FROM business_clients LIMIT 1;
         INSERT INTO business_projects(project_id, name, status, created_at, updated_at)
            VALUES ('p2', 'two', 'active', 't', 't');
         INSERT INTO business_work_orders(work_order_id, project_id, title, status, priority)
            VALUES ('w1', 'p1', 'first', 'created', 'blocker');
         INSERT INTO business_work_orders(work_order_id, project_id, title, status, blocked_from_status)
            VALUES ('w2', 'p2', 'second', 'blocked', 'in_progress');
         INSERT INTO business_work_order_artifacts(work_order_id, kind, instance_key, content)
            VALUES ('w1', 'security_scan', '', '{\"a\": 1}'),
                   ('w1', 'impact_affirmation', '', '{\"b\": 2}'),
                   ('w2', 'report', 'x', '{\"c\": 3}');
         INSERT INTO business_profiles(profile_id, client_id, name, created_at, updated_at)
            SELECT 'pr1', client_id, 'profile', 't', 't' FROM business_clients LIMIT 1;",
    )
    .unwrap();
    conn.pragma_update(None, "journal_mode", "DELETE").unwrap();
}

fn tables(conn: &Connection) -> BTreeMap<String, Vec<Vec<String>>> {
    let names: Vec<String> = schema_dump(conn)
        .unwrap()
        .into_iter()
        .filter(|o| o.kind == "table")
        .map(|o| o.name)
        .collect();
    names
        .into_iter()
        .map(|t| {
            let mut stmt = conn.prepare(&format!("SELECT * FROM \"{t}\"")).unwrap();
            let n = stmt.column_count();
            let mut rows: Vec<Vec<String>> = stmt
                .query_map([], |r| {
                    (0..n)
                        .map(|i| {
                            Ok(match r.get_ref(i)? {
                                rusqlite::types::ValueRef::Null => "NULL".to_string(),
                                rusqlite::types::ValueRef::Integer(v) => format!("i{v}"),
                                rusqlite::types::ValueRef::Real(v) => format!("r{v}"),
                                rusqlite::types::ValueRef::Text(v) => {
                                    format!("t{}", String::from_utf8_lossy(v))
                                }
                                rusqlite::types::ValueRef::Blob(v) => format!("b{v:?}"),
                            })
                        })
                        .collect()
                })
                .unwrap()
                .map(|r| r.unwrap())
                .collect();
            rows.sort();
            (t, rows)
        })
        .collect()
}

#[test]
fn the_port_leaves_what_python_executing_the_files_leaves() {
    let Some(exe) = python() else {
        eprintln!("skipped: no Python >= 3.11 on PATH (set DS_PYTHON)");
        return;
    };
    let dir = tempfile::tempdir().unwrap();
    let base = dir.path().join("base.db");
    match python_bootstrap(&exe, &base) {
        Ok(()) => {}
        Err(e) if e.contains("ModuleNotFoundError") => {
            eprintln!("skipped: {exe} cannot import the dream-studio core package: {e}");
            return;
        }
        Err(e) => panic!("python bootstrap failed: {e}"),
    }
    seed(&base);
    assert_eq!(applied_schema_version(&open(&base)), HEAD);

    for target in [162, 160, 158, 156, 155, 154, 153] {
        let (py_db, rs_db) = (
            dir.path().join(format!("py{target}.db")),
            dir.path().join(format!("rs{target}.db")),
        );
        fs::copy(&base, &py_db).unwrap();
        fs::copy(&base, &rs_db).unwrap();
        python_reverts(&exe, &py_db, target).unwrap();
        {
            let conn = open(&rs_db);
            let report = rollback_to(&conn, &migrations(), target).unwrap();
            assert_eq!(report.to_version, target);
        }

        let (py, rs) = (open(&py_db), open(&rs_db));
        assert_eq!(
            schema_dump(&rs).unwrap(),
            schema_dump(&py).unwrap(),
            "sqlite_master differs at {target}"
        );
        assert_eq!(versions(&rs), versions(&py), "versions differ at {target}");
        assert_eq!(tables(&rs), tables(&py), "rows differ at {target}");
        assert_eq!(applied_schema_version(&rs), target);
    }
}

#[test]
fn the_seed_has_rows_the_rollback_must_treat_differently() {
    // Guards the parity test against going vacuous: the seeded data exists at the head, an
    // impact_affirmation artifact is dropped by the 154 reverse and a security_scan one kept.
    let dir = tempfile::tempdir().unwrap();
    let db = migrated(dir.path(), "seed.db", HEAD);
    seed(&db);
    let conn = open(&db);
    let count = |sql: &str| conn.query_row(sql, [], |r| r.get::<_, i64>(0)).unwrap();
    assert_eq!(
        count("SELECT COUNT(*) FROM business_work_order_artifacts"),
        3
    );
    rollback_to(&conn, &migrations(), 153).unwrap();
    assert_eq!(
        count("SELECT COUNT(*) FROM business_work_order_artifacts"),
        2
    );
    assert_eq!(count("SELECT COUNT(*) FROM business_work_orders"), 2);
    assert_eq!(count("SELECT COUNT(*) FROM business_projects"), 2);
    let missing = Connection::open_with_flags(&db, OpenFlags::SQLITE_OPEN_READ_ONLY)
        .unwrap()
        .prepare("SELECT client_id FROM business_projects")
        .is_err();
    assert!(
        missing,
        "the 155 reverse dropped business_projects.client_id"
    );
}
