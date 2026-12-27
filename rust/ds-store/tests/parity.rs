//! Parity between the Python and Rust migration runners.
//!
//! Builds one database with Python's `bootstrap_database` and one with this crate, from the
//! same shipped migrations, and requires the same schema version and the same
//! `sqlite_master` contents (type, name, table, SQL text). It is skipped, with a message,
//! when no Python interpreter that can import `core` is found, so `cargo test` still runs
//! on a machine that has only a Rust toolchain.
//!
//! Set `DS_PYTHON` to choose the interpreter.

use std::path::{Path, PathBuf};
use std::process::Command;

use rusqlite::{Connection, OpenFlags};

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .expect("repo root")
}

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

fn python_bootstrap(exe: &str, db: &Path, target: Option<i64>) -> Result<i64, String> {
    let code = "import sys; from pathlib import Path; \
                from core.config.sqlite_bootstrap import bootstrap_database; \
                t = int(sys.argv[2]) if len(sys.argv) > 2 else None; \
                print(bootstrap_database(Path(sys.argv[1]), target_version=t))";
    let mut cmd = Command::new(exe);
    cmd.current_dir(repo_root())
        .env("PYTHONPATH", repo_root())
        .env("DREAM_STUDIO_CREATE_AUTHORITY", "1")
        .args(["-c", code])
        .arg(db);
    if let Some(t) = target {
        cmd.arg(t.to_string());
    }
    let out = cmd.output().map_err(|e| e.to_string())?;
    if !out.status.success() {
        return Err(String::from_utf8_lossy(&out.stderr).into_owned());
    }
    String::from_utf8_lossy(&out.stdout)
        .lines()
        .last()
        .and_then(|l| l.trim().parse().ok())
        .ok_or_else(|| "python printed no version".to_string())
}

fn dump(db: &Path) -> Vec<ds_store::SchemaObject> {
    let conn = Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY).unwrap();
    ds_store::schema_dump(&conn).unwrap()
}

fn assert_same_schema(target: Option<i64>) {
    let Some(exe) = python() else {
        eprintln!("skipped: no Python >= 3.11 on PATH (set DS_PYTHON)");
        return;
    };
    let dir = tempfile::tempdir().unwrap();
    let py_db = dir.path().join("py").join("studio.db");
    let rs_db = dir.path().join("rs").join("studio.db");
    std::fs::create_dir_all(py_db.parent().unwrap()).unwrap();

    let py_version = match python_bootstrap(&exe, &py_db, target) {
        Ok(v) => v,
        Err(e) if e.contains("ModuleNotFoundError") => {
            eprintln!("skipped: {exe} cannot import the dream-studio core package: {e}");
            return;
        }
        Err(e) => panic!("python bootstrap failed: {e}"),
    };
    let migrations = repo_root().join("core/event_store/migrations");
    let rs_version = ds_store::bootstrap_database(&rs_db, &migrations, target).unwrap();

    assert_eq!(rs_version, py_version, "schema versions differ");
    let (py, rs) = (dump(&py_db), dump(&rs_db));
    assert!(
        py.len() > 40,
        "python schema looks empty: {} objects",
        py.len()
    );
    let missing: Vec<_> = py
        .iter()
        .filter(|o| !rs.contains(o))
        .map(|o| &o.name)
        .collect();
    let extra: Vec<_> = rs
        .iter()
        .filter(|o| !py.contains(o))
        .map(|o| &o.name)
        .collect();
    assert!(
        missing.is_empty() && extra.is_empty(),
        "missing in rust: {missing:?}; extra in rust: {extra:?}"
    );
}

#[test]
fn fresh_database_matches_python_at_the_latest_version() {
    assert_same_schema(None);
}

#[test]
fn fresh_database_matches_python_at_a_capped_version() {
    assert_same_schema(Some(150));
}
