//! The DuckDB analytics store: its schema and `events_fact`, derived from the SQLite dual
//! canonical events (`core/analytics/duckdb_store.py`).
//!
//! The DDL is Python's own text, generated into `analytics_ddl.json` and run unchanged. The one
//! mechanism that differs: Python attaches the SQLite authority with DuckDB's `sqlite` extension
//! (`INSTALL sqlite`, which downloads it on first use); this crate reads the same rows with
//! `rusqlite`, stages them in DuckDB and runs the same `INSERT ... SELECT` over the staged table,
//! so it needs no extension and no network.
//!
//! The store is never authority: it can be deleted and rebuilt from the canonical events.

use std::path::Path;

use duckdb::Connection;
use rusqlite::types::ValueRef;
use serde_json::Value;

pub mod aggregate;

pub use aggregate::run_aggregation;

const DDL: &str = include_str!("../analytics_ddl.json");
const PRICING: &str = include_str!("../../ds-doors/pricing.json");

#[derive(Debug, thiserror::Error)]
pub enum Error {
    #[error("duckdb: {0}")]
    Duck(#[from] duckdb::Error),
    #[error("sqlite: {0}")]
    Sqlite(#[from] rusqlite::Error),
    #[error("io: {0}")]
    Io(#[from] std::io::Error),
    /// The analytics file is not a DuckDB store (`AnalyticsStoreFormatError`).
    #[error("{0}")]
    Format(String),
}

pub type Result<T> = std::result::Result<T, Error>;

pub(crate) fn ddl() -> Value {
    serde_json::from_str(DDL).expect("analytics_ddl.json is valid JSON")
}

fn text(ddl: &Value, key: &str) -> String {
    ddl[key].as_str().expect(key).to_string()
}

/// Guarantee the file at `path` is a native DuckDB store, or say why not
/// (`_ensure_native_duckdb`): absent or empty is fine, a SQLite file is removed so DuckDB can
/// create a native one in its place, a DuckDB file (`DUCK` at offset 8) is accepted, anything
/// else is refused.
pub fn ensure_native_duckdb(path: &Path) -> Result<()> {
    if !path.exists() {
        return Ok(());
    }
    let bytes = std::fs::read(path)?;
    let head = &bytes[..bytes.len().min(16)];
    if head.is_empty() {
        return Ok(());
    }
    if head.starts_with(b"SQLite format 3") {
        for suffix in ["", "-wal", "-shm"] {
            let mut name = path.as_os_str().to_owned();
            name.push(suffix);
            let _ = std::fs::remove_file(std::path::PathBuf::from(name));
        }
        return Ok(());
    }
    if !head.windows(4).any(|w| w == b"DUCK") {
        return Err(Error::Format(format!(
            "aggregate_metrics.db at {} is not a native DuckDB store (header={head:?}); refusing \
             to open it silently. The analytics store is rebuildable - delete the file to have it \
             recreated.",
            path.display()
        )));
    }
    Ok(())
}

/// Create every analytics table and read-model view (idempotent), as `ensure_analytics_schema`.
pub fn ensure_schema(conn: &Connection) -> Result<()> {
    let ddl = ddl();
    conn.execute_batch(&text(&ddl, "rollup_tables_ddl"))?;
    conn.execute_batch(&text(&ddl, "events_fact_ddl"))?;
    refresh_pricing_table(conn)?;
    conn.execute_batch(&text(&ddl, "projection_views_ddl"))?;
    Ok(())
}

/// `token_model_pricing`, rebuilt from the generated copy of `CLAUDE_MODEL_PRICING` that
/// `ds-doors` prices a token report from (`rust/ds-doors/pricing.json`).
fn refresh_pricing_table(conn: &Connection) -> Result<()> {
    let pricing: Value = serde_json::from_str(PRICING).expect("pricing.json is valid JSON");
    conn.execute_batch(
        "CREATE OR REPLACE TABLE token_model_pricing (\
         model VARCHAR, input_per_m DOUBLE, output_per_m DOUBLE, \
         cache_write_per_m DOUBLE, cache_read_per_m DOUBLE)",
    )?;
    for (model, p) in pricing.as_object().expect("pricing.json is an object") {
        conn.execute(
            "INSERT INTO token_model_pricing VALUES (?, ?, ?, ?, ?)",
            duckdb::params![
                model,
                p["input"].as_f64(),
                p["output"].as_f64(),
                p["cache_write"].as_f64(),
                p["cache_read"].as_f64()
            ],
        )?;
    }
    Ok(())
}

/// The source columns `events_fact` can read, in the order the staging table carries them.
fn wanted_columns(dims: &[String]) -> Vec<String> {
    let mut cols: Vec<String> = [
        "event_id",
        "event_type",
        "event_timestamp",
        "trace",
        "payload",
    ]
    .iter()
    .map(|s| s.to_string())
    .collect();
    cols.extend(dims.iter().cloned());
    cols
}

/// A SQLite cell as the text DuckDB's sqlite scanner would hand the query.
fn cell(v: ValueRef<'_>) -> Option<String> {
    match v {
        ValueRef::Null => None,
        ValueRef::Integer(n) => Some(n.to_string()),
        ValueRef::Real(f) => Some(f.to_string()),
        ValueRef::Text(t) => Some(String::from_utf8_lossy(t).into_owned()),
        ValueRef::Blob(b) => Some(String::from_utf8_lossy(b).into_owned()),
    }
}

/// Derive `events_fact` from the SQLite dual canonical events: every event not yet in the fact is
/// inserted (an anti-join on `event_id`, not a timestamp high-water, so a late-arriving event is
/// never skipped). `full_rebuild` clears the fact first. Returns the rows added.
pub fn derive_events_fact(
    conn: &Connection,
    studio_db: &Path,
    full_rebuild: bool,
    now: &str,
) -> Result<i64> {
    let ddl = ddl();
    let dims: Vec<String> = ddl["fact_dims"]
        .as_array()
        .expect("fact_dims")
        .iter()
        .map(|v| v.as_str().expect("dim").to_string())
        .collect();
    let sqlite = rusqlite::Connection::open_with_flags(
        studio_db,
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
    )?;
    if full_rebuild {
        conn.execute_batch("DELETE FROM events_fact")?;
    }
    let before: i64 = conn.query_row("SELECT COUNT(*) FROM events_fact", [], |r| r.get(0))?;
    for (table, src) in [
        ("ai_canonical_events", "ai"),
        ("business_canonical_events", "business"),
    ] {
        let present: Vec<String> = {
            let mut stmt = sqlite.prepare(&format!("PRAGMA table_info({table})"))?;
            let rows = stmt.query_map([], |r| r.get::<_, String>(1))?;
            rows.collect::<std::result::Result<_, _>>()?
        };
        let has_trace = present.iter().any(|c| c == "trace");
        let staged: Vec<String> = wanted_columns(&dims)
            .into_iter()
            .filter(|c| present.contains(c))
            .collect();
        stage(conn, &sqlite, table, &staged)?;

        let dim = |n: &str| -> String {
            let in_cols = present.iter().any(|c| c == n);
            if !has_trace {
                return if in_cols {
                    format!("e.{n}")
                } else {
                    "NULL".into()
                };
            }
            let from_trace = format!(
                "CASE WHEN json_valid(e.trace) THEN json_extract_string(e.trace,'$.{n}') END"
            );
            if in_cols {
                format!("COALESCE(e.{n}, {from_trace})")
            } else {
                from_trace
            }
        };
        let fact_dims: Vec<String> = dims[..13].iter().map(|c| dim(c)).collect();
        conn.execute_batch(&format!(
            "INSERT INTO events_fact SELECT e.event_id, '{src}', e.event_type, e.event_timestamp,
               {}, {},
               TRY_CAST(json_extract_string(e.payload,'$.input_tokens') AS BIGINT),
               TRY_CAST(json_extract_string(e.payload,'$.output_tokens') AS BIGINT),
               TRY_CAST(json_extract_string(e.payload,'$.duration_ms') AS BIGINT),
               TRY_CAST(json_extract_string(e.payload,'$.exit_code') AS BIGINT),
               json_extract_string(e.payload,'$.status'),
               json_extract_string(e.payload,'$.outcome_status'), e.payload
             FROM s_{table} e
             WHERE NOT EXISTS (SELECT 1 FROM events_fact f WHERE f.event_id = e.event_id)",
            fact_dims.join(", "),
            dim("severity"),
        ))?;
        conn.execute_batch(&format!("DROP TABLE s_{table}"))?;
    }
    // Best-effort, like Python: a failed stamp never fails the refresh.
    let _ = conn.execute(
        "INSERT OR REPLACE INTO _aggregate_meta (key, value) VALUES ('last_aggregated_at', ?)",
        duckdb::params![now],
    );
    let after: i64 = conn.query_row("SELECT COUNT(*) FROM events_fact", [], |r| r.get(0))?;
    Ok(after - before)
}

/// Copy the columns of one SQLite canonical table into a VARCHAR staging table `s_<table>`.
fn stage(
    conn: &Connection,
    sqlite: &rusqlite::Connection,
    table: &str,
    cols: &[String],
) -> Result<()> {
    let defs: Vec<String> = cols.iter().map(|c| format!("{c} VARCHAR")).collect();
    conn.execute_batch(&format!(
        "CREATE OR REPLACE TABLE s_{table} ({})",
        defs.join(", ")
    ))?;
    let mut stmt = sqlite.prepare(&format!("SELECT {} FROM {table}", cols.join(", ")))?;
    let mut rows = stmt.query([])?;
    let mut appender = conn.appender(&format!("s_{table}"))?;
    while let Some(row) = rows.next()? {
        let values: Vec<Option<String>> = (0..cols.len())
            .map(|i| row.get_ref(i).map(cell))
            .collect::<std::result::Result<_, _>>()?;
        appender.append_row(duckdb::appender_params_from_iter(values))?;
    }
    appender.flush()?;
    Ok(())
}
