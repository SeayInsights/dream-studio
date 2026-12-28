//! The rollback runner: revert the newest migrations of a database with the paired reverse
//! files in `<migrations>/rollback/`.
//!
//! Python has no runner for these files. `docs/migrations.md` calls them "the reviewed,
//! version-controlled recovery path" and `core/gates/migration_rollback_pairing.py` checks that
//! each forward migration from 154 has one, but nothing applies them. So the reference this
//! module is tested against is what the files themselves do: Python's `split_statements`
//! executing each reverse file in turn on a migrated database (`tests/rollback.rs`).
//!
//! # Contract
//!
//! * `rollback_to(conn, migrations_dir, target)` reverts every applied version above `target`,
//!   newest first, and deletes its `_schema_version` row. A database at 163 rolled back to 160
//!   runs the reverse files 163, 162, 161 and is left at version 160.
//! * Everything is checked before anything is touched: every version to revert has exactly one
//!   reverse file (migrations up to 153 have none, so a database cannot be rolled back past
//!   154), and the database is not newer than, or unknown to, the forward migrations.
//! * The whole run is one transaction. A reverse file that fails leaves the database exactly as
//!   it was, and the error names the version and the statement.
//! * `PRAGMA foreign_keys` is a no-op inside a transaction, so the runner owns it: it turns
//!   enforcement off for the run (the table-rebuild files in the set need that; their own
//!   `PRAGMA foreign_keys=...` lines are harmless no-ops in the transaction), refuses to commit
//!   if the run created a foreign-key violation that was not there before, and restores the
//!   setting afterwards.

use std::collections::BTreeSet;
use std::fs;
use std::path::{Path, PathBuf};

use rusqlite::Connection;
use serde::Serialize;

use crate::{
    applied_schema_version, migration_files, split_statements, Migration, Result, StoreError,
};

/// The directory of reverse files that belongs to a migrations directory.
pub fn rollback_dir(migrations_dir: &Path) -> PathBuf {
    migrations_dir.join("rollback")
}

/// One reverse file that was applied.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Reverted {
    pub version: i64,
    pub file: String,
}

/// What a rollback did.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct RollbackReport {
    pub from_version: i64,
    pub to_version: i64,
    pub reverted: Vec<Reverted>,
}

/// The applied versions above `target`, newest first.
fn applied_above(conn: &Connection, target: i64) -> Result<Vec<i64>> {
    let table_exists: bool = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = '_schema_version')",
        [],
        |row| row.get(0),
    )?;
    if !table_exists {
        return Err(StoreError::NotAnAuthority);
    }
    let mut stmt = conn
        .prepare("SELECT version FROM _schema_version WHERE version > ?1 ORDER BY version DESC")?;
    let rows = stmt.query_map([target], |row| row.get::<_, i64>(0))?;
    let mut out = Vec::new();
    for row in rows {
        out.push(row?);
    }
    Ok(out)
}

/// The reverse files that would run for a rollback to `target`, newest first, after every
/// check that does not need a transaction. Nothing is changed.
pub fn plan_rollback(
    conn: &Connection,
    migrations_dir: &Path,
    target: i64,
) -> Result<Vec<Migration>> {
    if target < 0 {
        return Err(StoreError::BadRollbackTarget {
            target,
            reason: "a version cannot be negative".into(),
        });
    }
    let current = applied_schema_version(conn);
    if target > current {
        return Err(StoreError::BadRollbackTarget {
            target,
            reason: format!("the database is at v{current}, which is older"),
        });
    }
    let applied = applied_above(conn, target)?;

    let forward: BTreeSet<i64> = migration_files(migrations_dir)?
        .iter()
        .map(|m| m.version)
        .collect();
    let latest = forward.iter().next_back().copied().unwrap_or(0);
    if current > latest {
        return Err(StoreError::NewerThanCode { current, latest });
    }
    let unknown: Vec<i64> = applied
        .iter()
        .copied()
        .filter(|v| !forward.contains(v))
        .collect();
    if !unknown.is_empty() {
        return Err(StoreError::UnknownVersions(unknown));
    }

    let reverse = migration_files(&rollback_dir(migrations_dir))?;
    let mut plan = Vec::new();
    let mut missing = Vec::new();
    for version in &applied {
        let mut found = reverse.iter().filter(|m| m.version == *version);
        match (found.next(), found.next()) {
            (Some(m), None) => plan.push(m.clone()),
            (None, _) => missing.push(*version),
            (Some(_), Some(_)) => return Err(StoreError::AmbiguousRollback(*version)),
        }
    }
    if !missing.is_empty() {
        return Err(StoreError::NoRollback(missing));
    }
    Ok(plan)
}

fn foreign_key_violations(conn: &Connection) -> Result<BTreeSet<(String, i64, String, i64)>> {
    let mut stmt = conn.prepare("PRAGMA foreign_key_check")?;
    let rows = stmt.query_map([], |row| {
        Ok((
            row.get::<_, String>(0)?,
            row.get::<_, Option<i64>>(1)?.unwrap_or(-1),
            row.get::<_, String>(2)?,
            row.get::<_, i64>(3)?,
        ))
    })?;
    let mut out = BTreeSet::new();
    for row in rows {
        out.insert(row?);
    }
    Ok(out)
}

/// Revert every applied version above `target`; return what ran.
pub fn rollback_to(
    conn: &Connection,
    migrations_dir: &Path,
    target: i64,
) -> Result<RollbackReport> {
    let from_version = applied_schema_version(conn);
    let plan = plan_rollback(conn, migrations_dir, target)?;
    if plan.is_empty() {
        return Ok(RollbackReport {
            from_version,
            to_version: from_version,
            reverted: Vec::new(),
        });
    }

    // Read every file before the first statement runs, so an unreadable file changes nothing.
    let mut scripts = Vec::new();
    for migration in &plan {
        let text = fs::read_to_string(&migration.path).map_err(|source| StoreError::Io {
            path: migration.path.clone(),
            source,
        })?;
        scripts.push((migration, split_statements(&text)));
    }

    let foreign_keys: bool = conn.query_row("PRAGMA foreign_keys", [], |row| row.get(0))?;
    conn.pragma_update(None, "foreign_keys", "OFF")?;
    let outcome = revert_all(conn, &scripts);
    // Restore the setting whatever happened; a failure here is not worth masking the outcome.
    let restored = conn.pragma_update(
        None,
        "foreign_keys",
        if foreign_keys { "ON" } else { "OFF" },
    );
    outcome?;
    restored?;

    Ok(RollbackReport {
        from_version,
        to_version: applied_schema_version(conn),
        reverted: plan
            .iter()
            .map(|m| Reverted {
                version: m.version,
                file: m
                    .path
                    .file_name()
                    .map(|n| n.to_string_lossy().into_owned())
                    .unwrap_or_default(),
            })
            .collect(),
    })
}

fn revert_all(conn: &Connection, scripts: &[(&Migration, Vec<String>)]) -> Result<()> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    match revert_in_transaction(conn, scripts) {
        Ok(()) => {
            conn.execute_batch("COMMIT")?;
            Ok(())
        }
        Err(err) => {
            // The transaction may already be gone; the error to report is the first one.
            let _ = conn.execute_batch("ROLLBACK");
            Err(err)
        }
    }
}

fn revert_in_transaction(conn: &Connection, scripts: &[(&Migration, Vec<String>)]) -> Result<()> {
    let before = foreign_key_violations(conn)?;
    for (migration, statements) in scripts {
        for statement in statements {
            conn.execute_batch(statement)
                .map_err(|source| StoreError::Statement {
                    version: migration.version,
                    statement: statement.chars().take(160).collect(),
                    source,
                })?;
        }
        conn.execute(
            "DELETE FROM _schema_version WHERE version = ?1",
            [migration.version],
        )?;
    }
    let created: Vec<String> = foreign_key_violations(conn)?
        .difference(&before)
        .map(|(table, rowid, parent, _)| format!("{table} row {rowid} -> {parent}"))
        .collect();
    if created.is_empty() {
        Ok(())
    } else {
        Err(StoreError::ForeignKeyViolations(created))
    }
}

/// The version a rollback of the newest `steps` applied migrations leaves (the current one for
/// 0; 0 when `steps` reaches past the oldest, which no reverse file set covers).
pub fn target_for_steps(conn: &Connection, steps: usize) -> Result<i64> {
    let applied = applied_above(conn, -1)?;
    Ok(applied.get(steps).copied().unwrap_or(0))
}
