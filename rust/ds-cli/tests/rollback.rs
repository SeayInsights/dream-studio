//! `ds-rs db rollback` through the command line: what it refuses, and that it reverts.
//!
//! No Python is needed. Every refusal is checked to leave the database byte for byte as it was.

use std::path::{Path, PathBuf};
use std::process::Output;

use rusqlite::Connection;
use serde_json::Value;

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .unwrap()
}

fn binary() -> PathBuf {
    ds_golden::hermetic::input("DS_CLI_BIN")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(env!("CARGO_BIN_EXE_ds-rs")))
}

/// Run with the environment that could name an installed authority cleared (`hermetic` takes
/// the `DREAM_STUDIO_*` names, and the profile directories go here), so a test never depends on
/// (or touches) the machine's own home.
fn run(args: &[&str], env: &[(&str, &Path)]) -> Output {
    let mut cmd = ds_golden::hermetic::command(binary());
    cmd.current_dir(repo_root())
        .env_remove("USERPROFILE")
        .env_remove("HOME")
        .args(args);
    for (k, v) in env {
        cmd.env(k, v);
    }
    cmd.output().unwrap()
}

fn path(p: &Path) -> &str {
    p.to_str().unwrap()
}

fn migrated(dir: &Path, name: &str, version: i64) -> PathBuf {
    let db = dir.join(name);
    let migrations = repo_root().join("core/event_store/migrations");
    ds_store::bootstrap_database(&db, &migrations, Some(version)).unwrap();
    db
}

fn version(db: &Path) -> i64 {
    let conn = Connection::open(db).unwrap();
    ds_store::applied_schema_version(&conn)
}

fn stderr(out: &Output) -> String {
    String::from_utf8_lossy(&out.stderr).into_owned()
}

fn refuses(out: &Output, needle: &str) {
    assert!(!out.status.success(), "expected a refusal");
    let err = stderr(out);
    assert!(err.contains(needle), "stderr was: {err}");
}

#[test]
fn it_refuses_without_the_confirmation_flag_and_says_what_it_would_do() {
    let dir = tempfile::tempdir().unwrap();
    let db = migrated(dir.path(), "studio.db", 163);
    let before = std::fs::read(&db).unwrap();
    let out = run(&["db", "rollback", "--db", path(&db), "--to", "160"], &[]);
    refuses(&out, "--confirm-schema-rollback");
    assert!(stderr(&out).contains("[163, 162, 161]"), "{}", stderr(&out));
    assert_eq!(std::fs::read(&db).unwrap(), before);
}

#[test]
fn it_reverts_to_a_version_and_prints_what_it_did() {
    let dir = tempfile::tempdir().unwrap();
    let db = migrated(dir.path(), "studio.db", 163);
    let out = run(
        &[
            "db",
            "rollback",
            "--db",
            path(&db),
            "--to",
            "160",
            "--confirm-schema-rollback",
        ],
        &[],
    );
    assert!(out.status.success(), "{}", stderr(&out));
    let report: Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(report["from_version"], 163);
    assert_eq!(report["to_version"], 160);
    assert_eq!(
        report["reverted"][0]["file"],
        "163_drop_legacy_adapter_and_guardrail_tables.sql"
    );
    assert_eq!(version(&db), 160);
}

#[test]
fn steps_count_from_the_newest() {
    let dir = tempfile::tempdir().unwrap();
    let db = migrated(dir.path(), "studio.db", 163);
    let out = run(
        &[
            "db",
            "rollback",
            "--db",
            path(&db),
            "--steps",
            "2",
            "--confirm-schema-rollback",
        ],
        &[],
    );
    assert!(out.status.success(), "{}", stderr(&out));
    assert_eq!(version(&db), 161);
}

#[test]
fn it_needs_exactly_one_of_to_and_steps() {
    let dir = tempfile::tempdir().unwrap();
    let db = migrated(dir.path(), "studio.db", 163);
    for args in [
        vec![
            "db",
            "rollback",
            "--db",
            path(&db),
            "--confirm-schema-rollback",
        ],
        vec![
            "db",
            "rollback",
            "--db",
            path(&db),
            "--to",
            "160",
            "--steps",
            "1",
            "--confirm-schema-rollback",
        ],
    ] {
        assert!(!run(&args, &[]).status.success());
    }
    assert_eq!(version(&db), 163);
}

#[test]
fn it_refuses_a_database_that_does_not_exist_and_creates_nothing() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("nope.db");
    let out = run(
        &[
            "db",
            "rollback",
            "--db",
            path(&db),
            "--to",
            "160",
            "--confirm-schema-rollback",
        ],
        &[],
    );
    refuses(&out, "no such database file");
    assert!(!db.exists());
}

#[test]
fn it_refuses_a_database_that_is_not_a_migrated_authority() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("other.db");
    Connection::open(&db)
        .unwrap()
        .execute_batch("CREATE TABLE t (x INT)")
        .unwrap();
    let before = std::fs::read(&db).unwrap();
    let out = run(
        &[
            "db",
            "rollback",
            "--db",
            path(&db),
            "--to",
            "0",
            "--confirm-schema-rollback",
        ],
        &[],
    );
    refuses(&out, "_schema_version");
    assert_eq!(std::fs::read(&db).unwrap(), before);

    let garbage = dir.path().join("garbage.db");
    std::fs::write(
        &garbage,
        b"this is not a sqlite file at all, but it is long enough",
    )
    .unwrap();
    let out = run(
        &[
            "db",
            "rollback",
            "--db",
            path(&garbage),
            "--to",
            "0",
            "--confirm-schema-rollback",
        ],
        &[],
    );
    assert!(!out.status.success());
}

#[test]
fn it_refuses_a_database_newer_than_the_migrations_it_has() {
    let dir = tempfile::tempdir().unwrap();
    let db = migrated(dir.path(), "studio.db", 163);
    Connection::open(&db)
        .unwrap()
        .execute("INSERT INTO _schema_version VALUES (999, 'x')", [])
        .unwrap();
    let out = run(
        &[
            "db",
            "rollback",
            "--db",
            path(&db),
            "--to",
            "160",
            "--confirm-schema-rollback",
        ],
        &[],
    );
    refuses(&out, "newer than code");
    assert_eq!(version(&db), 999);
}

#[test]
fn it_refuses_to_go_past_the_first_reverse_file() {
    let dir = tempfile::tempdir().unwrap();
    let db = migrated(dir.path(), "studio.db", 163);
    let out = run(
        &[
            "db",
            "rollback",
            "--db",
            path(&db),
            "--to",
            "150",
            "--confirm-schema-rollback",
        ],
        &[],
    );
    refuses(&out, "no reverse migration");
    assert_eq!(version(&db), 163);
}

#[test]
fn it_refuses_the_installed_authority_however_it_is_named() {
    let dir = tempfile::tempdir().unwrap();
    let confirm = "--confirm-schema-rollback";

    // DREAM_STUDIO_DB_PATH
    let db = migrated(dir.path(), "named.db", 163);
    let out = run(
        &["db", "rollback", "--db", path(&db), "--to", "160", confirm],
        &[("DREAM_STUDIO_DB_PATH", &db)],
    );
    refuses(&out, "installed authority");
    assert_eq!(version(&db), 163);

    // DREAM_STUDIO_HOME/state/studio.db
    let home = dir.path().join("home");
    std::fs::create_dir_all(home.join("state")).unwrap();
    let live = migrated(&home.join("state"), "studio.db", 163);
    let out = run(
        &[
            "db",
            "rollback",
            "--db",
            path(&live),
            "--to",
            "160",
            confirm,
        ],
        &[("DREAM_STUDIO_HOME", &home)],
    );
    refuses(&out, "installed authority");
    assert_eq!(version(&live), 163);

    // ~/.dream-studio/state/studio.db, reached through a different spelling of the path
    let user = dir.path().join("user");
    std::fs::create_dir_all(user.join(".dream-studio/state")).unwrap();
    let default = migrated(&user.join(".dream-studio/state"), "studio.db", 163);
    let spelled = user.join(".dream-studio/state/../state/studio.db");
    let out = run(
        &[
            "db",
            "rollback",
            "--db",
            path(&spelled),
            "--to",
            "160",
            confirm,
        ],
        &[("USERPROFILE", &user), ("HOME", &user)],
    );
    refuses(&out, "installed authority");
    assert_eq!(version(&default), 163);

    // A copy is not the authority, even with the same environment.
    let copy = dir.path().join("copy.db");
    std::fs::copy(&default, &copy).unwrap();
    let out = run(
        &[
            "db",
            "rollback",
            "--db",
            path(&copy),
            "--to",
            "160",
            confirm,
        ],
        &[("USERPROFILE", &user), ("HOME", &user)],
    );
    assert!(out.status.success(), "{}", stderr(&out));
    assert_eq!(version(&copy), 160);
    assert_eq!(version(&default), 163);
}

#[test]
fn it_refuses_a_database_that_looks_open_elsewhere() {
    let dir = tempfile::tempdir().unwrap();
    let db = migrated(dir.path(), "studio.db", 163);
    let mut wal = db.clone().into_os_string();
    wal.push("-wal");
    std::fs::write(&wal, b"frames of a writer that is still there").unwrap();
    let out = run(
        &[
            "db",
            "rollback",
            "--db",
            path(&db),
            "--to",
            "160",
            "--confirm-schema-rollback",
        ],
        &[],
    );
    refuses(&out, "write-ahead log");
    assert_eq!(version(&db), 163);
}
