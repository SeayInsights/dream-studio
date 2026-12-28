//! Where a query reads, and whether Python would have read it the same way.
//!
//! Python's read commands are not pure reads. `core.event_store.studio_db._connect` opens the
//! authority, sets WAL, and runs `run_migrations`: every migration newer than the database
//! and no newer than the code is APPLIED (a live authority skips the ones above
//! `.released_version`, with a warning), and a database newer than the code raises. A
//! routed query has to be one where none of that would happen, otherwise Rust would answer
//! from a schema Python had just changed (or refused). [`open`] therefore returns a
//! connection only when the database has the authority schema and Python's `_connect` would
//! leave it alone; anything else is `None`, and Python answers.
//!
//! The home is resolved as `ds` does: `--home` beats everything, else `DREAM_STUDIO_HOME`.
//! With neither (an installed app defaults to the home recorded in its own venv, which only
//! Python can read), or with a home spelled with `~`, or with `DREAM_STUDIO_DB_PATH` naming
//! a different file than `<home>/state/studio.db`, the answer is Python's.

use std::path::{Path, PathBuf};
use std::time::Duration;

use rusqlite::{Connection, OpenFlags};

include!(concat!(env!("OUT_DIR"), "/migrations.rs"));

/// The process environment and working directory, as arguments so tests need not set them.
pub struct Env<'a> {
    pub var: &'a dyn Fn(&str) -> Option<String>,
    pub cwd: PathBuf,
}

/// An environment variable as Python's `if os.environ.get(name):` sees it: empty is unset.
fn set(env: &Env, name: &str) -> Option<String> {
    (env.var)(name).filter(|v| !v.is_empty())
}

fn absolute(path: &str, cwd: &Path) -> PathBuf {
    let p = Path::new(path);
    if p.is_absolute() {
        p.to_path_buf()
    } else {
        cwd.join(p)
    }
}

/// The home and the authority file a command reads, or `None` when only Python can say.
pub fn locate(home_arg: Option<&str>, env: &Env) -> Option<(PathBuf, PathBuf)> {
    let home = match home_arg {
        // `Path(args.home) if args.home else None`: an empty --home is no --home.
        Some("") => return None,
        Some(h) => absolute(h, &env.cwd),
        None => {
            let h = set(env, "DREAM_STUDIO_HOME")?;
            if h.starts_with('~') {
                return None; // Python expands it; this does not
            }
            let home = absolute(&h, &env.cwd);
            if let Some(db) = set(env, "DREAM_STUDIO_DB_PATH") {
                if absolute(&db, &env.cwd) != home.join("state").join("studio.db") {
                    return None; // another file is "the default authority" for the lost-home check
                }
            }
            home
        }
    };
    let db = home.join("state").join("studio.db");
    Some((home, db))
}

/// Python's `has_authority_schema`: a database holding `_schema_version` (a missing file does
/// not open, an empty one holds no table, so neither gets here).
fn has_schema(conn: &Connection) -> bool {
    conn.query_row(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = '_schema_version'",
        [],
        |_| Ok(()),
    )
    .is_ok()
}

/// `applied_schema_version`: `MAX(version)`, 0 when there is none.
fn applied_version(conn: &Connection) -> Option<i64> {
    conn.query_row("SELECT MAX(version) FROM _schema_version", [], |r| {
        r.get::<_, Option<i64>>(0)
    })
    .ok()
    .map(|v| v.unwrap_or(0))
}

/// `activated_migration_version`: the integer in `migrations-activated-version` beside the
/// database, 0 when absent or not a run of digits.
fn activated_version(db: &Path) -> i64 {
    let Some(parent) = db.parent() else { return 0 };
    let Ok(text) = std::fs::read_to_string(parent.join("migrations-activated-version")) else {
        return 0;
    };
    let text = text.trim();
    if !text.is_empty() && text.chars().all(|c| c.is_ascii_digit()) {
        text.parse().unwrap_or(0)
    } else {
        0
    }
}

/// What Python's `run_migrations` does to a database at `current`.
#[derive(Debug, PartialEq, Eq, Clone, Copy)]
pub enum Migration {
    /// Nothing is pending: the open is a plain open of the same schema, in silence.
    Nothing,
    /// Only unreleased migrations are pending: Python skips them, reads or writes as is, and
    /// prints a `RuntimeWarning` on standard error that names its own source file and line
    /// (which Rust cannot print identically).
    SkipsWithWarning,
    /// Python applies a migration (the file changes) or raises (a database newer than the code).
    ChangesOrRefuses,
}

/// `run_migrations` for a database at `current`.
///
/// The authority is "live" for the `unreleased` rule because it sits under the home in use,
/// which is where it always is here. A pending migration at or below the released version
/// (the shipped sentinel, or what `ds migrate activate` recorded beside this database) is
/// applied by Python; above it, skipped with a warning unless
/// `DREAM_STUDIO_APPLY_UNRELEASED` is set. A database newer than the code raises.
pub fn migration_effect(current: i64, db: &Path, env: &Env) -> Migration {
    let Some(latest) = VERSIONS.last().copied() else {
        return Migration::ChangesOrRefuses; // no migrations recorded in this build: cannot tell
    };
    if current > latest {
        return Migration::ChangesOrRefuses;
    }
    let mut pending = VERSIONS
        .iter()
        .filter(|v| **v > current && **v <= latest)
        .peekable();
    if pending.peek().is_none() {
        return Migration::Nothing;
    }
    let released = SHIPPED_RELEASED.max(activated_version(db));
    let apply_unreleased = set(env, "DREAM_STUDIO_APPLY_UNRELEASED").is_some();
    if pending.all(|v| !apply_unreleased && *v > released) {
        Migration::SkipsWithWarning
    } else {
        Migration::ChangesOrRefuses
    }
}

/// True when Python's `run_migrations` would not change a database at `current`.
fn leaves_database_alone(current: i64, db: &Path, env: &Env) -> bool {
    migration_effect(current, db, env) != Migration::ChangesOrRefuses
}

/// How a routed command treats Python's standard-error warning about skipped migrations.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Stderr {
    /// The read commands: standard output and the exit code are the contract, so a database
    /// that makes Python warn is answered (without the warning).
    Tolerated,
    /// The write commands: standard error is compared byte for byte too, so only a database
    /// Python opens in silence is answered.
    Exact,
}

/// A read-only connection to the authority, only when Python's own open of it would be a
/// plain open of the same schema (see [`Stderr`] for the one case the caller decides).
pub fn open_with(db: &Path, env: &Env, stderr: Stderr) -> Option<Connection> {
    let conn = Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY).ok()?;
    conn.busy_timeout(Duration::from_secs(30)).ok()?;
    // No `_schema_version` table is a failed query here: the same refusal as `has_schema`.
    let current = applied_version(&conn)?;
    let answers = match stderr {
        Stderr::Tolerated => leaves_database_alone(current, db, env),
        Stderr::Exact => migration_effect(current, db, env) == Migration::Nothing,
    };
    answers.then_some(conn)
}

/// [`open_with`] for the read commands.
pub fn open(db: &Path, env: &Env) -> Option<Connection> {
    open_with(db, env, Stderr::Tolerated)
}

/// The spool a command writes: `<home>/events`, or `DS_SPOOL_ROOT` when no `--home` was given
/// and it is set (`--home` sets `DS_SPOOL_ROOT` itself, to `<home>/events`).
pub fn spool_root(home_arg: Option<&str>, home: &Path, env: &Env) -> PathBuf {
    match (home_arg, set(env, "DS_SPOOL_ROOT")) {
        (None, Some(s)) => absolute(&s, &env.cwd),
        _ => home.join("events"),
    }
}

/// A read-only connection for the commands that open the file with a bare
/// `sqlite3.connect` (client and profile reads): no migration runs, so only the schema
/// check applies.
pub fn open_unmigrated(db: &Path) -> Option<Connection> {
    let conn = Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY).ok()?;
    conn.busy_timeout(Duration::from_secs(30)).ok()?;
    has_schema(&conn).then_some(conn)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn env_with<'a>(var: &'a dyn Fn(&str) -> Option<String>) -> Env<'a> {
        Env {
            var,
            cwd: PathBuf::from("/w"),
        }
    }

    #[test]
    fn the_home_flag_names_the_authority_and_beats_the_environment() {
        let var = |n: &str| (n == "DREAM_STUDIO_HOME").then(|| "/other".to_string());
        let env = env_with(&var);
        let (home, db) = locate(Some("/h"), &env).unwrap();
        assert_eq!(home, Path::new("/h"));
        assert_eq!(db, Path::new("/h/state/studio.db"));
        assert_eq!(locate(Some("rel"), &env).unwrap().0, Path::new("/w/rel"));
        assert_eq!(locate(Some(""), &env), None);
    }

    #[test]
    fn without_the_flag_only_an_unambiguous_environment_answers() {
        let none = |_: &str| None;
        assert_eq!(locate(None, &env_with(&none)), None);
        let tilde = |n: &str| (n == "DREAM_STUDIO_HOME").then(|| "~/x".to_string());
        assert_eq!(locate(None, &env_with(&tilde)), None);
        let empty = |n: &str| (n == "DREAM_STUDIO_HOME").then(String::new);
        assert_eq!(locate(None, &env_with(&empty)), None);
        let home = |n: &str| (n == "DREAM_STUDIO_HOME").then(|| "/h".to_string());
        assert_eq!(
            locate(None, &env_with(&home)).unwrap().1,
            Path::new("/h/state/studio.db")
        );
        // A different DREAM_STUDIO_DB_PATH makes another file the "default authority".
        let split = |n: &str| match n {
            "DREAM_STUDIO_HOME" => Some("/h".to_string()),
            "DREAM_STUDIO_DB_PATH" => Some("/elsewhere.db".to_string()),
            _ => None,
        };
        assert_eq!(locate(None, &env_with(&split)), None);
        let same = |n: &str| match n {
            "DREAM_STUDIO_HOME" => Some("/h".to_string()),
            "DREAM_STUDIO_DB_PATH" => Some("/h/state/studio.db".to_string()),
            _ => None,
        };
        assert!(locate(None, &env_with(&same)).is_some());
    }

    #[test]
    fn the_migration_rule_follows_python() {
        let none = |_: &str| None;
        let env = env_with(&none);
        let latest = *VERSIONS.last().expect("this build records the migrations");
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("studio.db");
        // At the latest version nothing is pending.
        assert!(leaves_database_alone(latest, &db, &env));
        // Newer than the code: Python raises.
        assert!(!leaves_database_alone(latest + 1, &db, &env));
        // Behind, with every pending migration released: Python applies them.
        if SHIPPED_RELEASED >= latest {
            assert!(!leaves_database_alone(latest - 1, &db, &env));
        } else {
            // Behind only by unreleased migrations: skipped, so the read is plain...
            assert!(leaves_database_alone(SHIPPED_RELEASED, &db, &env));
            // ...unless the operator opted in to applying them...
            let opt_in = |n: &str| (n == "DREAM_STUDIO_APPLY_UNRELEASED").then(|| "1".to_string());
            assert!(!leaves_database_alone(
                SHIPPED_RELEASED,
                &db,
                &env_with(&opt_in)
            ));
            // ...or a released migration is pending.
            assert!(!leaves_database_alone(SHIPPED_RELEASED - 1, &db, &env));
            // An activation recorded beside the database releases the rest.
            std::fs::write(dir.path().join("migrations-activated-version"), "999\n").unwrap();
            assert!(!leaves_database_alone(SHIPPED_RELEASED, &db, &env));
        }
    }

    #[test]
    fn the_migration_effect_names_what_python_does() {
        let none = |_: &str| None;
        let env = env_with(&none);
        let latest = *VERSIONS.last().unwrap();
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("studio.db");
        assert_eq!(migration_effect(latest, &db, &env), Migration::Nothing);
        assert_eq!(
            migration_effect(latest + 1, &db, &env),
            Migration::ChangesOrRefuses
        );
        if SHIPPED_RELEASED < latest {
            assert_eq!(
                migration_effect(SHIPPED_RELEASED, &db, &env),
                Migration::SkipsWithWarning
            );
        }
    }

    #[test]
    fn a_write_command_answers_only_where_python_is_silent() {
        let none = |_: &str| None;
        let env = env_with(&none);
        let latest = *VERSIONS.last().unwrap();
        let dir = tempfile::tempdir().unwrap();
        let db = database_at(dir.path(), &[latest]);
        assert!(open_with(&db, &env, Stderr::Exact).is_some());
        assert!(open_with(&db, &env, Stderr::Tolerated).is_some());
        if SHIPPED_RELEASED < latest {
            // Behind only by unreleased migrations: Python warns on standard error.
            std::fs::remove_file(&db).unwrap();
            let db = database_at(dir.path(), &[SHIPPED_RELEASED]);
            assert!(open_with(&db, &env, Stderr::Exact).is_none());
            assert!(open_with(&db, &env, Stderr::Tolerated).is_some());
        }
        // Nothing applied, newer than the code, no `_schema_version`: never.
        for versions in [vec![], vec![latest + 1]] {
            std::fs::remove_file(dir.path().join("studio.db")).unwrap();
            let db = database_at(dir.path(), &versions);
            assert!(
                open_with(&db, &env, Stderr::Exact).is_none(),
                "{versions:?}"
            );
        }
    }

    #[test]
    fn the_spool_follows_the_home_flag_or_the_environment() {
        let var = |n: &str| (n == "DS_SPOOL_ROOT").then(|| "/s".to_string());
        let env = env_with(&var);
        // `--home` sets DS_SPOOL_ROOT to its own events directory, so the flag wins.
        assert_eq!(
            spool_root(Some("/h"), Path::new("/h"), &env),
            Path::new("/h/events")
        );
        assert_eq!(spool_root(None, Path::new("/h"), &env), Path::new("/s"));
        let none = |_: &str| None;
        assert_eq!(
            spool_root(None, Path::new("/h"), &env_with(&none)),
            Path::new("/h/events")
        );
    }

    /// A database file whose `_schema_version` holds exactly `versions`.
    fn database_at(dir: &Path, versions: &[i64]) -> PathBuf {
        let db = dir.join("studio.db");
        let conn = Connection::open(&db).unwrap();
        conn.execute_batch(
            "CREATE TABLE _schema_version (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)",
        )
        .unwrap();
        for v in versions {
            conn.execute("INSERT INTO _schema_version VALUES (?1, 'x')", [v])
                .unwrap();
        }
        db
    }

    #[test]
    fn open_answers_only_where_python_would_leave_the_database_alone() {
        let none = |_: &str| None;
        let env = env_with(&none);
        let latest = *VERSIONS.last().unwrap();
        let dir = tempfile::tempdir().unwrap();
        let db = database_at(dir.path(), &[latest]);
        assert!(open(&db, &env).is_some(), "at the latest version");
        assert!(open_unmigrated(&db).is_some());
        // Behind by a released migration (or by all of them): Python would apply it first.
        std::fs::remove_file(&db).unwrap();
        let db = database_at(dir.path(), &[]);
        assert!(
            open(&db, &env).is_none(),
            "nothing applied: Python migrates"
        );
        // ...which the commands that do not migrate do not care about.
        assert!(open_unmigrated(&db).is_some());
        // Newer than the code: Python raises.
        std::fs::remove_file(&db).unwrap();
        let db = database_at(dir.path(), &[latest + 1]);
        assert!(open(&db, &env).is_none());
    }

    #[test]
    fn a_missing_empty_or_schemaless_database_is_never_opened() {
        let none = |_: &str| None;
        let env = env_with(&none);
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("studio.db");
        assert!(open(&db, &env).is_none() && open_unmigrated(&db).is_none());
        std::fs::write(&db, b"").unwrap();
        assert!(open(&db, &env).is_none() && open_unmigrated(&db).is_none());
        let conn = Connection::open(&db).unwrap();
        conn.execute("CREATE TABLE other (a)", []).unwrap();
        drop(conn);
        assert!(open(&db, &env).is_none() && open_unmigrated(&db).is_none());
        std::fs::write(&db, b"this is not a database at all, just text").unwrap();
        assert!(open(&db, &env).is_none() && open_unmigrated(&db).is_none());
    }
}
