//! Rust port of the Dream Studio SQLite authority layer.
//!
//! This crate is the first slice of the Rust port. It reimplements, and is tested for
//! byte-for-byte schema parity against, the Python migration runner in
//! `core/config/sqlite_bootstrap.py` (`split_statements`, `migration_files`,
//! `run_migrations`, `bootstrap_database`) for the fresh-install path.
//!
//! # What is ported
//!
//! * `split_statements`: the line-oriented splitter that keeps trigger `BEGIN ... END`
//!   blocks whole.
//! * Migration discovery: `[0-9]*.sql` files in a directory, ordered by file name, version
//!   taken from the number before the first underscore.
//! * The apply loop: for every migration newer than the recorded version, run each
//!   statement, then record the version in `_schema_version`.
//! * The rollback runner (`rollback.rs`), which applies the reverse files in
//!   `migrations/rollback/`. Python has none; see that module for the contract.
//! * The connection settings `bootstrap_database` applies (foreign keys on, WAL,
//!   synchronous NORMAL, 30 s busy timeout).
//!
//! # What is deliberately not ported
//!
//! * The partial-fixture tolerances in the Python loop (swallowing "no such table" and
//!   "no such column" for the pre-baseline `ds_*`, `memory_entries`, `fts_gotchas` and
//!   `*_usage_*` tables). They exist for databases created before migrations 001-141 were
//!   squashed into the 142 baseline; this runner applies the shipped migrations, which
//!   start at that baseline, so only "duplicate column name" and "no such module" are
//!   tolerated and every other error surfaces.
//! * The live-authority guards (released-version gate, pre-migration backup, refusal to
//!   create an authority at a path that lost one). Those are policy on top of the runner,
//!   not part of the schema contract, and stay in Python until the CLI is ported.

mod rollback;

pub use rollback::{
    plan_rollback, rollback_dir, rollback_to, target_for_steps, Reverted, RollbackReport,
};

use std::fs;
use std::path::{Path, PathBuf};
use std::time::Duration;

use regex::Regex;
use rusqlite::Connection;
use serde::Serialize;

/// Everything that can go wrong in this crate.
#[derive(Debug, thiserror::Error)]
pub enum StoreError {
    #[error("sqlite error: {0}")]
    Sqlite(#[from] rusqlite::Error),
    #[error("io error on {path}: {source}")]
    Io {
        path: PathBuf,
        #[source]
        source: std::io::Error,
    },
    #[error(
        "Database schema v{current} is newer than code v{latest}. \
         Update dream-studio to a compatible version."
    )]
    NewerThanCode { current: i64, latest: i64 },
    #[error("migration file name has no leading version number: {0}")]
    BadMigrationName(String),
    #[error("migration {version} failed on statement `{statement}`: {source}")]
    Statement {
        version: i64,
        statement: String,
        #[source]
        source: rusqlite::Error,
    },
    #[error("the database has no _schema_version table, so it is not an authority this runner can roll back")]
    NotAnAuthority,
    #[error("cannot roll back to v{target}: {reason}")]
    BadRollbackTarget { target: i64, reason: String },
    #[error("applied versions {0:?} have no forward migration in this directory; refusing to roll back a database this code does not know")]
    UnknownVersions(Vec<i64>),
    #[error("no reverse migration for version(s) {0:?} (reverses exist from 154 on); nothing was changed")]
    NoRollback(Vec<i64>),
    #[error("more than one reverse migration for version {0}; nothing was changed")]
    AmbiguousRollback(i64),
    #[error("the rollback would leave foreign-key violations ({0:?}); it was not applied")]
    ForeignKeyViolations(Vec<String>),
}

pub type Result<T> = std::result::Result<T, StoreError>;

/// Split SQL text into executable statements, keeping trigger blocks whole.
///
/// Mirrors `core.config.sqlite_bootstrap.split_statements` line for line: blank lines and
/// `--` comment lines are dropped, a line containing the word `BEGIN` opens a block, and a
/// line that ends in `;` closes the statement unless it is inside a block that has not yet
/// reached `END;`.
pub fn split_statements(sql_text: &str) -> Vec<String> {
    let begin = Regex::new(r"\bBEGIN\b").expect("static regex");
    let mut statements: Vec<String> = Vec::new();
    let mut current: Vec<&str> = Vec::new();
    let mut depth: i32 = 0;

    for line in sql_text.lines() {
        let stripped = line.trim();
        if stripped.is_empty() || stripped.starts_with("--") {
            continue;
        }

        current.push(line);
        let upper = stripped.to_uppercase();

        if begin.is_match(&upper) {
            depth += 1;
        }

        if stripped.ends_with(';') {
            let end_token = upper.trim_end_matches(';').trim_end();
            if depth > 0 && end_token.ends_with("END") {
                depth -= 1;
            }
            if depth == 0 {
                let stmt = finish(&current);
                if !stmt.is_empty() {
                    statements.push(stmt);
                }
                current.clear();
            }
        }
    }

    if !current.is_empty() {
        let stmt = finish(&current);
        if !stmt.is_empty() {
            statements.push(stmt);
        }
    }

    statements
}

fn finish(lines: &[&str]) -> String {
    lines
        .join("\n")
        .trim()
        .trim_end_matches(';')
        .trim()
        .to_string()
}

/// A migration file and the version number its name carries.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Migration {
    pub version: i64,
    pub path: PathBuf,
}

/// Parse the version out of a migration file name (`163_drop_x.sql` -> 163).
pub fn migration_version(path: &Path) -> Result<i64> {
    let stem = path
        .file_stem()
        .and_then(|s| s.to_str())
        .ok_or_else(|| StoreError::BadMigrationName(path.display().to_string()))?;
    stem.split('_')
        .next()
        .and_then(|head| head.parse::<i64>().ok())
        .ok_or_else(|| StoreError::BadMigrationName(path.display().to_string()))
}

/// Ordered `[0-9]*.sql` files in `dir`; an absent directory is an empty list, as in Python.
pub fn migration_files(dir: &Path) -> Result<Vec<Migration>> {
    if !dir.is_dir() {
        return Ok(Vec::new());
    }
    let mut names: Vec<PathBuf> = Vec::new();
    let entries = fs::read_dir(dir).map_err(|source| StoreError::Io {
        path: dir.to_path_buf(),
        source,
    })?;
    for entry in entries {
        let entry = entry.map_err(|source| StoreError::Io {
            path: dir.to_path_buf(),
            source,
        })?;
        let path = entry.path();
        let is_migration = path.is_file()
            && path.extension().and_then(|e| e.to_str()) == Some("sql")
            && path
                .file_name()
                .and_then(|n| n.to_str())
                .and_then(|n| n.chars().next())
                .is_some_and(|c| c.is_ascii_digit());
        if is_migration {
            names.push(path);
        }
    }
    names.sort();
    names
        .into_iter()
        .map(|path| {
            Ok(Migration {
                version: migration_version(&path)?,
                path,
            })
        })
        .collect()
}

/// Highest migration version present in `dir` (0 when there are none).
pub fn latest_migration_version(dir: &Path) -> Result<i64> {
    Ok(migration_files(dir)?
        .iter()
        .map(|m| m.version)
        .max()
        .unwrap_or(0))
}

/// Highest applied version, or 0 before the first migration.
pub fn applied_schema_version(conn: &Connection) -> i64 {
    conn.query_row("SELECT MAX(version) FROM _schema_version", [], |row| {
        row.get::<_, Option<i64>>(0)
    })
    .ok()
    .flatten()
    .unwrap_or(0)
}

/// Errors the Python runner skips on a fresh install.
fn is_tolerated(err: &rusqlite::Error) -> bool {
    let msg = err.to_string().to_lowercase();
    msg.contains("duplicate column name") || msg.contains("no such module")
}

/// Apply every pending migration in `dir` and return the resulting schema version.
///
/// `target_version` caps the version applied, as in Python.
pub fn run_migrations(conn: &Connection, dir: &Path, target_version: Option<i64>) -> Result<i64> {
    conn.execute_batch(
        "CREATE TABLE IF NOT EXISTS _schema_version (\
         version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)",
    )?;

    let current = applied_schema_version(conn);
    let files = migration_files(dir)?;
    if files.is_empty() {
        return Ok(current);
    }

    let latest = files.iter().map(|m| m.version).max().unwrap_or(0);
    let latest_code = target_version.map_or(latest, |t| latest.min(t));
    if current > latest {
        return Err(StoreError::NewerThanCode { current, latest });
    }

    for migration in &files {
        if migration.version <= current || migration.version > latest_code {
            continue;
        }
        let sql_text = fs::read_to_string(&migration.path).map_err(|source| StoreError::Io {
            path: migration.path.clone(),
            source,
        })?;
        for stmt in split_statements(&sql_text) {
            if let Err(err) = conn.execute_batch(&stmt) {
                if is_tolerated(&err) {
                    continue;
                }
                return Err(StoreError::Statement {
                    version: migration.version,
                    statement: stmt.chars().take(160).collect(),
                    source: err,
                });
            }
        }
        // Python writes `datetime.now(UTC).isoformat()`: microseconds and a +00:00 offset.
        conn.execute(
            "INSERT INTO _schema_version(version, applied_at) \
             VALUES(?1, strftime('%Y-%m-%dT%H:%M:%f000+00:00', 'now'))",
            [migration.version],
        )?;
    }

    Ok(applied_schema_version(conn))
}

/// Create or migrate the database at `db_path`; the Rust twin of `bootstrap_database`.
pub fn bootstrap_database(db_path: &Path, dir: &Path, target_version: Option<i64>) -> Result<i64> {
    if let Some(parent) = db_path.parent() {
        if !parent.as_os_str().is_empty() {
            fs::create_dir_all(parent).map_err(|source| StoreError::Io {
                path: parent.to_path_buf(),
                source,
            })?;
        }
    }
    let conn = Connection::open(db_path)?;
    conn.busy_timeout(Duration::from_secs(30))?;
    conn.pragma_update(None, "foreign_keys", "ON")?;
    conn.pragma_update(None, "journal_mode", "WAL")?;
    conn.pragma_update(None, "synchronous", "NORMAL")?;
    run_migrations(&conn, dir, target_version)
}

/// One row of `sqlite_master`, the unit of schema comparison.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Serialize)]
pub struct SchemaObject {
    pub kind: String,
    pub name: String,
    pub tbl_name: String,
    pub sql: Option<String>,
}

/// Every schema object except SQLite's own `sqlite_*` bookkeeping, sorted by kind and name.
pub fn schema_dump(conn: &Connection) -> Result<Vec<SchemaObject>> {
    let mut stmt = conn.prepare(
        "SELECT type, name, tbl_name, sql FROM sqlite_master \
         WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name",
    )?;
    let rows = stmt.query_map([], |row| {
        Ok(SchemaObject {
            kind: row.get(0)?,
            name: row.get(1)?,
            tbl_name: row.get(2)?,
            sql: row.get(3)?,
        })
    })?;
    let mut out = Vec::new();
    for row in rows {
        out.push(row?);
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn splits_plain_statements_and_drops_comments() {
        let sql = "-- header\nCREATE TABLE a (x INT);\n\nCREATE TABLE b (y INT);\n";
        assert_eq!(
            split_statements(sql),
            vec!["CREATE TABLE a (x INT)", "CREATE TABLE b (y INT)"]
        );
    }

    #[test]
    fn keeps_a_trigger_block_whole() {
        let sql =
            "CREATE TRIGGER t AFTER INSERT ON a\nBEGIN\n  UPDATE b SET y = 1;\nEND;\nSELECT 1;\n";
        let got = split_statements(sql);
        assert_eq!(got.len(), 2);
        assert!(got[0].starts_with("CREATE TRIGGER t"));
        assert!(got[0].ends_with("END"));
        assert_eq!(got[1], "SELECT 1");
    }

    #[test]
    fn a_trailing_statement_without_a_semicolon_is_kept() {
        assert_eq!(split_statements("SELECT 1"), vec!["SELECT 1"]);
    }

    #[test]
    fn migration_version_reads_the_leading_number() {
        assert_eq!(migration_version(Path::new("163_drop_x.sql")).unwrap(), 163);
        assert!(migration_version(Path::new("readme.sql")).is_err());
    }

    #[test]
    fn runs_pending_migrations_in_order_and_records_versions() {
        let dir = tempfile::tempdir().unwrap();
        fs::write(dir.path().join("001_a.sql"), "CREATE TABLE a (x INT);").unwrap();
        fs::write(
            dir.path().join("002_b.sql"),
            "ALTER TABLE a ADD COLUMN y INT;",
        )
        .unwrap();
        fs::write(dir.path().join("notes.txt"), "ignored").unwrap();
        let conn = Connection::open_in_memory().unwrap();
        assert_eq!(run_migrations(&conn, dir.path(), None).unwrap(), 2);
        // A second run is a no-op, and a duplicate column is tolerated, not fatal.
        assert_eq!(run_migrations(&conn, dir.path(), None).unwrap(), 2);
        conn.execute("INSERT INTO a(x, y) VALUES (1, 2)", [])
            .unwrap();
    }

    #[test]
    fn target_version_caps_the_apply() {
        let dir = tempfile::tempdir().unwrap();
        fs::write(dir.path().join("001_a.sql"), "CREATE TABLE a (x INT);").unwrap();
        fs::write(dir.path().join("002_b.sql"), "CREATE TABLE b (x INT);").unwrap();
        let conn = Connection::open_in_memory().unwrap();
        assert_eq!(run_migrations(&conn, dir.path(), Some(1)).unwrap(), 1);
        assert!(conn.prepare("SELECT 1 FROM b").is_err());
    }

    #[test]
    fn a_database_newer_than_the_code_is_refused() {
        let dir = tempfile::tempdir().unwrap();
        fs::write(dir.path().join("001_a.sql"), "CREATE TABLE a (x INT);").unwrap();
        let conn = Connection::open_in_memory().unwrap();
        run_migrations(&conn, dir.path(), None).unwrap();
        conn.execute("INSERT INTO _schema_version VALUES (9, 'x')", [])
            .unwrap();
        assert!(matches!(
            run_migrations(&conn, dir.path(), None),
            Err(StoreError::NewerThanCode {
                current: 9,
                latest: 1
            })
        ));
    }

    #[test]
    fn any_other_sql_error_surfaces_with_the_version() {
        let dir = tempfile::tempdir().unwrap();
        fs::write(
            dir.path().join("001_a.sql"),
            "CREATE TABLE a (x INT);\nINSERT INTO nope VALUES (1);",
        )
        .unwrap();
        let conn = Connection::open_in_memory().unwrap();
        assert!(matches!(
            run_migrations(&conn, dir.path(), None),
            Err(StoreError::Statement { version: 1, .. })
        ));
    }
}
