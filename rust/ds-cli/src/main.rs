//! `ds-rs`: the Rust port's command line.
//!
//! ```text
//! ds-rs db migrate|schema-version|schema-dump --db FILE
//! ds-rs events write|submit|query --db FILE
//! ds-rs spool write|ingest --root DIR
//! ds-rs projections list|run|rebuild --db FILE
//! ```
//!
//! Every command prints one JSON document on stdout; an error goes to stderr with exit code 1.

use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use clap::{Args, Parser, Subcommand};
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Value};

#[derive(Parser)]
#[command(name = "ds-rs", version, about = "Dream Studio, Rust port")]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand)]
enum Command {
    /// The schema: migrate a database, read its version, dump its objects.
    #[command(subcommand)]
    Db(Db),
    /// Canonical events: write, validate and write, read.
    #[command(subcommand)]
    Events(Events),
    /// The file spool in front of the database.
    #[command(subcommand)]
    Spool(Spool),
    /// The projection engine.
    #[command(subcommand)]
    Projections(Projections),
}

#[derive(Args)]
struct DbPath {
    /// The SQLite database.
    #[arg(long)]
    db: PathBuf,
}

#[derive(Subcommand)]
enum Db {
    /// Apply the migrations to a database, creating it if needed.
    Migrate {
        #[command(flatten)]
        db: DbPath,
        #[arg(
            long,
            env = "DS_MIGRATIONS_DIR",
            default_value = "core/event_store/migrations"
        )]
        migrations: PathBuf,
        /// Stop at this migration number.
        #[arg(long)]
        target: Option<i64>,
    },
    /// The highest migration the database has applied.
    SchemaVersion(DbPath),
    /// Every table, index, view and trigger, with its SQL.
    SchemaDump(DbPath),
}

#[derive(Subcommand)]
enum Events {
    /// Write one envelope straight to the dual-canonical tables, without validating it.
    Write {
        #[command(flatten)]
        db: DbPath,
        /// The envelope (JSON); standard input when omitted.
        #[arg(long)]
        event: Option<PathBuf>,
    },
    /// Validate one envelope and write it; an invalid one is refused and, unless
    /// `--no-failure-events`, an `event.validation.failed` event is written in its place.
    Submit {
        #[command(flatten)]
        db: DbPath,
        #[arg(long)]
        event: Option<PathBuf>,
        #[arg(
            long,
            env = "DS_EVENT_TAXONOMY",
            default_value = "docs/canonical/event_taxonomy_v1.json"
        )]
        taxonomy: PathBuf,
        #[arg(
            long,
            env = "DS_EVENT_SCHEMA",
            default_value = "docs/canonical/canonical_event_v1_schema.json"
        )]
        schema: PathBuf,
        #[arg(long)]
        no_failure_events: bool,
    },
    /// Read events, newest first.
    Query {
        #[command(flatten)]
        db: DbPath,
        /// SQL LIKE pattern; `%` is a wildcard.
        #[arg(long = "type")]
        event_type: Option<String>,
        #[arg(long)]
        start: Option<String>,
        #[arg(long)]
        end: Option<String>,
        #[arg(long, default_value_t = 100)]
        limit: i64,
        /// Match a trace field, `KEY=VALUE`; repeatable.
        #[arg(long = "trace")]
        trace: Vec<String>,
    },
}

#[derive(Subcommand)]
enum Spool {
    /// Put one envelope in the spool inbox.
    Write {
        #[arg(long)]
        root: PathBuf,
        /// The envelope (JSON); standard input when omitted.
        file: Option<PathBuf>,
    },
    /// Move everything in the inbox into the database.
    Ingest {
        #[arg(long)]
        root: PathBuf,
        #[command(flatten)]
        db: DbPath,
    },
}

#[derive(Subcommand)]
enum Projections {
    /// The projections the engine knows, with what each consumes and writes.
    List,
    /// Process due retries and new events, for one projection or all.
    Run {
        #[command(flatten)]
        db: DbPath,
        #[arg(long)]
        projection: Option<String>,
    },
    /// Clear a projection's tables and replay every event it consumes.
    Rebuild {
        #[command(flatten)]
        db: DbPath,
        #[arg(long, conflicts_with = "all", required_unless_present = "all")]
        projection: Option<String>,
        #[arg(long)]
        all: bool,
    },
}

type Out = Result<Value, String>;

fn read_json(file: Option<&Path>) -> Result<Value, String> {
    let mut text = String::new();
    match file {
        Some(path) => {
            text = std::fs::read_to_string(path).map_err(|e| format!("{}: {e}", path.display()))?
        }
        None => {
            std::io::stdin()
                .read_to_string(&mut text)
                .map_err(|e| e.to_string())?;
        }
    }
    serde_json::from_str(&text).map_err(|e| e.to_string())
}

fn read_only(db: &Path) -> Result<Connection, String> {
    Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY).map_err(|e| e.to_string())
}

/// A read-write connection with foreign keys on, as the Python engine's connections are.
fn read_write(db: &Path) -> Result<Connection, String> {
    let conn = Connection::open_with_flags(
        db,
        OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_URI,
    )
    .map_err(|e| e.to_string())?;
    conn.pragma_update(None, "foreign_keys", "ON")
        .map_err(|e| e.to_string())?;
    conn.busy_timeout(std::time::Duration::from_secs(30))
        .map_err(|e| e.to_string())?;
    Ok(conn)
}

fn results_json(results: &[ds_projections::ProjectionResult]) -> Value {
    json!(results
        .iter()
        .map(|r| json!({
            "projection": r.projection_name,
            "events_processed": r.events_processed,
            "rows_written": r.rows_written,
            "errors": r.errors,
        }))
        .collect::<Vec<_>>())
}

fn db(cmd: Db) -> Out {
    match cmd {
        Db::Migrate {
            db,
            migrations,
            target,
        } => {
            let version = ds_store::bootstrap_database(&db.db, &migrations, target)
                .map_err(|e| e.to_string())?;
            Ok(json!({ "schema_version": version }))
        }
        Db::SchemaVersion(db) => Ok(json!({
            "schema_version": ds_store::applied_schema_version(&read_only(&db.db)?)
        })),
        Db::SchemaDump(db) => {
            let conn = read_only(&db.db)?;
            let objects = ds_store::schema_dump(&conn).map_err(|e| e.to_string())?;
            Ok(json!({
                "schema_version": ds_store::applied_schema_version(&conn),
                "objects": objects,
            }))
        }
    }
}

fn events(cmd: Events) -> Out {
    match cmd {
        Events::Write { db, event } => {
            let envelope = read_json(event.as_deref())?;
            let out =
                ds_events::write_dual_canonical(&envelope, &db.db).map_err(|e| e.to_string())?;
            Ok(json!({
                "business_inserted": out.business_inserted,
                "ai_inserted": out.ai_inserted,
                "raw_only": out.raw_only,
            }))
        }
        Events::Submit {
            db,
            event,
            taxonomy,
            schema,
            no_failure_events,
        } => {
            let envelope = read_json(event.as_deref())?;
            let validator = ds_events::validator::Validator::load(&taxonomy, &schema)
                .map_err(|e| e.to_string())?;
            let store = ds_events::EventStore::new(&db.db, validator, !no_failure_events);
            let written = store.write_event(&envelope).map_err(|e| e.to_string())?;
            Ok(json!({ "written": written }))
        }
        Events::Query {
            db,
            event_type,
            start,
            end,
            limit,
            trace,
        } => {
            let mut query = ds_events::EventQuery {
                event_type,
                start_time: start,
                end_time: end,
                limit,
                ..Default::default()
            };
            for kv in trace {
                let (k, v) = kv
                    .split_once('=')
                    .ok_or_else(|| format!("--trace wants KEY=VALUE, got {kv:?}"))?;
                query.trace_filter.push((k.to_string(), Value::from(v)));
            }
            let found =
                ds_events::query_events(&read_only(&db.db)?, &query).map_err(|e| e.to_string())?;
            serde_json::to_value(found).map_err(|e| e.to_string())
        }
    }
}

fn spool(cmd: Spool) -> Out {
    match cmd {
        Spool::Write { root, file } => {
            let envelope = read_json(file.as_deref())?;
            let dest = ds_spool::write_event(&envelope, &root).map_err(|e| e.to_string())?;
            Ok(json!({ "written": dest.display().to_string() }))
        }
        Spool::Ingest { root, db } => {
            let r = ds_spool::ingest_pending(&root, &db.db).map_err(|e| e.to_string())?;
            Ok(json!({
                "processed": r.processed,
                "failed": r.failed,
                "skipped": r.skipped,
                "lock_error": r.lock_error,
            }))
        }
    }
}

fn projections(cmd: Projections) -> Out {
    match cmd {
        Projections::List => Ok(json!(ds_projections::builtin()
            .iter()
            .map(|p| json!({
                "name": p.name,
                "consumes": p.consumed_event_types,
                "writes": p.target_tables,
                "max_retries": p.retry_policy.max_retries,
            }))
            .collect::<Vec<_>>())),
        Projections::Run { db, projection } => {
            let conn = read_write(&db.db)?;
            let engine = ds_projections::Engine::new(&conn, ds_projections::builtin())
                .map_err(|e| e.to_string())?;
            let results = engine
                .run_cycle(projection.as_deref())
                .map_err(|e| e.to_string())?;
            Ok(results_json(&results))
        }
        Projections::Rebuild {
            db,
            projection,
            all,
        } => {
            let conn = read_write(&db.db)?;
            let engine = ds_projections::Engine::new(&conn, ds_projections::builtin())
                .map_err(|e| e.to_string())?;
            let results = if all {
                engine.rebuild_all().map_err(|e| e.to_string())?
            } else {
                vec![engine
                    .rebuild(projection.as_deref().unwrap_or_default())
                    .map_err(|e| e.to_string())?]
            };
            Ok(results_json(&results))
        }
    }
}

fn main() -> ExitCode {
    let out = match Cli::parse().command {
        Command::Db(c) => db(c),
        Command::Events(c) => events(c),
        Command::Spool(c) => spool(c),
        Command::Projections(c) => projections(c),
    };
    match out {
        Ok(value) => {
            println!("{value}");
            ExitCode::SUCCESS
        }
        Err(msg) => {
            eprintln!("ds-rs: {msg}");
            ExitCode::FAILURE
        }
    }
}
