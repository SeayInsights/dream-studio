//! Parity between the Python and Rust migration runners.
//!
//! Python's `bootstrap_database` migrated a database from the shipped migrations once, and its
//! schema version and every `sqlite_master` row (type, name, table, SQL text) were recorded in
//! `tests/golden/` (see `ds-golden`; `rust/tools/regen-golden.sh` re-records them). The test builds
//! the same database with this crate and compares. No Python runs in a normal `cargo test`;
//! `DS_GOLDEN=check` runs the live reference and requires the fixture to still match it.

use std::path::Path;

use ds_golden::{assert_same, golden, migrations_dir};
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Value};

/// What the reference prints: the schema version `bootstrap_database` returns, and every
/// `sqlite_master` row but SQLite's own bookkeeping, in the order `schema_dump` uses.
const PY_SCHEMA: &str = r#"
import json, sqlite3, sys
from pathlib import Path
from core.config.sqlite_bootstrap import bootstrap_database
db = Path(sys.argv[1])
target = int(sys.argv[2]) if len(sys.argv) > 2 else None
version = bootstrap_database(db, target_version=target)
conn = sqlite3.connect(db)
rows = conn.execute(
    "SELECT type, name, tbl_name, sql FROM sqlite_master "
    "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
).fetchall()
conn.close()
print(json.dumps({"version": version, "objects": [list(r) for r in rows]}))
"#;

fn dump(db: &Path) -> Value {
    let conn = Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY).unwrap();
    let objects: Vec<Value> = ds_store::schema_dump(&conn)
        .unwrap()
        .into_iter()
        .map(|o| json!([o.kind, o.name, o.tbl_name, o.sql]))
        .collect();
    json!(objects)
}

fn assert_same_schema(name: &str, target: Option<i64>) {
    let want = golden(
        env!("CARGO_MANIFEST_DIR"),
        name,
        &json!({"target": target}),
        |py| {
            let dir = tempfile::tempdir().unwrap();
            let db = dir.path().join("py").join("studio.db");
            std::fs::create_dir_all(db.parent().unwrap()).unwrap();
            let mut args = vec![db.to_str().unwrap().to_string()];
            args.extend(target.map(|t| t.to_string()));
            let args: Vec<&str> = args.iter().map(String::as_str).collect();
            serde_json::from_str(&py.run(PY_SCHEMA, &args)).unwrap()
        },
    );

    let dir = tempfile::tempdir().unwrap();
    let rs_db = dir.path().join("rs").join("studio.db");
    std::fs::create_dir_all(rs_db.parent().unwrap()).unwrap();
    let rs_version = ds_store::bootstrap_database(&rs_db, &migrations_dir(), target).unwrap();

    assert_eq!(json!(rs_version), want["version"], "schema versions differ");
    let want_objects = want["objects"].as_array().unwrap();
    assert!(
        want_objects.len() > 40,
        "the recorded schema looks empty: {} objects",
        want_objects.len()
    );
    let rs = dump(&rs_db);
    let rs_objects = rs.as_array().unwrap();
    let key = |o: &Value| format!("{}:{}", o[0].as_str().unwrap(), o[1].as_str().unwrap());
    let missing: Vec<_> = want_objects
        .iter()
        .filter(|o| !rs_objects.contains(o))
        .map(key)
        .collect();
    let extra: Vec<_> = rs_objects
        .iter()
        .filter(|o| !want_objects.contains(o))
        .map(key)
        .collect();
    assert!(
        missing.is_empty() && extra.is_empty(),
        "missing in rust: {missing:?}; extra in rust: {extra:?}"
    );
    assert_same(&rs, &want["objects"], name);
}

#[test]
fn fresh_database_matches_python_at_the_latest_version() {
    assert_same_schema("schema_latest", None);
}

#[test]
fn fresh_database_matches_python_at_a_capped_version() {
    assert_same_schema("schema_capped_150", Some(150));
}
