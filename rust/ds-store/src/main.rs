//! `ds-store`: command-line front end for the Rust authority layer.
//!
//! ```text
//! ds-store migrate --db studio.db [--migrations DIR] [--target N]
//! ds-store schema-version --db studio.db
//! ds-store schema-dump --db studio.db
//! ```
//!
//! Every command prints one JSON document on stdout and exits non-zero on error.

use std::path::PathBuf;
use std::process::ExitCode;

use rusqlite::{Connection, OpenFlags};
use serde_json::json;

const DEFAULT_MIGRATIONS: &str = "core/event_store/migrations";

struct Args {
    command: String,
    db: Option<PathBuf>,
    migrations: PathBuf,
    target: Option<i64>,
}

fn parse(mut argv: impl Iterator<Item = String>) -> Result<Args, String> {
    let command = argv
        .next()
        .ok_or("missing command: migrate | schema-version | schema-dump")?;
    let mut args = Args {
        command,
        db: None,
        migrations: std::env::var_os("DS_MIGRATIONS_DIR")
            .map_or_else(|| PathBuf::from(DEFAULT_MIGRATIONS), PathBuf::from),
        target: None,
    };
    while let Some(flag) = argv.next() {
        let mut value = |name: &str| argv.next().ok_or(format!("{name} needs a value"));
        match flag.as_str() {
            "--db" => args.db = Some(PathBuf::from(value("--db")?)),
            "--migrations" => args.migrations = PathBuf::from(value("--migrations")?),
            "--target" => {
                let raw = value("--target")?;
                args.target = Some(
                    raw.parse()
                        .map_err(|_| format!("--target is not a number: {raw}"))?,
                );
            }
            other => return Err(format!("unknown argument: {other}")),
        }
    }
    Ok(args)
}

fn run(args: &Args) -> Result<serde_json::Value, String> {
    let db = args.db.as_ref().ok_or("--db is required")?;
    match args.command.as_str() {
        "migrate" => {
            let version = ds_store::bootstrap_database(db, &args.migrations, args.target)
                .map_err(|e| e.to_string())?;
            Ok(json!({ "schema_version": version }))
        }
        "schema-version" => {
            let conn = Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY)
                .map_err(|e| e.to_string())?;
            Ok(json!({ "schema_version": ds_store::applied_schema_version(&conn) }))
        }
        "schema-dump" => {
            let conn = Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY)
                .map_err(|e| e.to_string())?;
            let objects = ds_store::schema_dump(&conn).map_err(|e| e.to_string())?;
            Ok(json!({
                "schema_version": ds_store::applied_schema_version(&conn),
                "objects": objects,
            }))
        }
        other => Err(format!("unknown command: {other}")),
    }
}

fn main() -> ExitCode {
    match parse(std::env::args().skip(1)).and_then(|args| run(&args)) {
        Ok(out) => {
            println!("{out}");
            ExitCode::SUCCESS
        }
        Err(msg) => {
            eprintln!("ds-store: {msg}");
            ExitCode::FAILURE
        }
    }
}
