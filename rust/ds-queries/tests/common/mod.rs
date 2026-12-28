//! A seeded authority and a way to run a `ds` line against it.

// Each test binary uses some of these helpers and not the others.
#![allow(dead_code)]

use std::path::{Path, PathBuf};

use ds_queries::{run, Env, Outcome};
use rusqlite::Connection;

/// A fresh home whose authority is migrated (by the Rust runner) and seeded with `seed.sql`.
pub fn seeded_home() -> (tempfile::TempDir, PathBuf) {
    seeded(&[include_str!("../seed.sql")])
}

/// The same, with the project, milestone and design-brief rows of `seed_projects.sql` on top.
pub fn seeded_home_with_projects() -> (tempfile::TempDir, PathBuf) {
    seeded(&[
        include_str!("../seed.sql"),
        include_str!("../seed_projects.sql"),
    ])
}

fn seeded(seeds: &[&str]) -> (tempfile::TempDir, PathBuf) {
    let dir = tempfile::tempdir().unwrap();
    let home = dir.path().join("home");
    let db = home.join("state").join("studio.db");
    std::fs::create_dir_all(db.parent().unwrap()).unwrap();
    ds_golden::rust_bootstrap(&db);
    let conn = Connection::open(&db).unwrap();
    // Python's sqlite3 leaves foreign keys off, and the seed holds a dependency on a work
    // order that does not exist (the `missing` end `show` reports).
    conn.execute_batch("PRAGMA foreign_keys = OFF").unwrap();
    for seed in seeds {
        conn.execute_batch(seed).unwrap();
    }
    drop(conn);
    (dir, home)
}

/// `ds --home HOME ARGS...` through the port, with no environment of its own.
pub fn run_line(home: &Path, args: &[String]) -> Option<Outcome> {
    let mut line = vec!["--home".to_string(), home.to_str().unwrap().to_string()];
    line.extend(args.iter().cloned());
    let var = |_: &str| None;
    let env = Env {
        var: &var,
        cwd: home.to_path_buf(),
    };
    run(&line, &env)
}
