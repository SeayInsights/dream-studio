//! `ds-events write|query`: the writer and reader as commands, for scripts and parity runs.

use std::io::Read;
use std::path::PathBuf;
use std::process::ExitCode;

use rusqlite::{Connection, OpenFlags};
use serde_json::Value;

const USAGE: &str = "\
usage:
  ds-events write --db PATH [--event FILE|-]       write one envelope (JSON), stdin by default
  ds-events query --db PATH [--type LIKE] [--start TS] [--end TS] [--limit N] [--trace KEY=VALUE]...

query prints a JSON array of events, newest first.";

fn flag(args: &[String], name: &str) -> Option<String> {
    args.iter()
        .position(|a| a == name)
        .and_then(|i| args.get(i + 1).cloned())
}

fn run(args: Vec<String>) -> Result<(), String> {
    let cmd = args.first().map(String::as_str).unwrap_or("");
    let db = flag(&args, "--db").map(PathBuf::from).ok_or(USAGE)?;
    match cmd {
        "write" => {
            let source = flag(&args, "--event").unwrap_or_else(|| "-".into());
            let mut text = String::new();
            if source == "-" {
                std::io::stdin()
                    .read_to_string(&mut text)
                    .map_err(|e| e.to_string())?;
            } else {
                text = std::fs::read_to_string(&source).map_err(|e| e.to_string())?;
            }
            let envelope: Value = serde_json::from_str(&text).map_err(|e| e.to_string())?;
            let out = ds_events::write_dual_canonical(&envelope, &db).map_err(|e| e.to_string())?;
            println!(
                "{{\"business_inserted\": {}, \"ai_inserted\": {}, \"raw_only\": {}}}",
                out.business_inserted, out.ai_inserted, out.raw_only
            );
            Ok(())
        }
        "query" => {
            let conn = Connection::open_with_flags(&db, OpenFlags::SQLITE_OPEN_READ_ONLY)
                .map_err(|e| e.to_string())?;
            let mut q = ds_events::EventQuery {
                event_type: flag(&args, "--type"),
                start_time: flag(&args, "--start"),
                end_time: flag(&args, "--end"),
                ..Default::default()
            };
            if let Some(n) = flag(&args, "--limit") {
                q.limit = n
                    .parse()
                    .map_err(|_| format!("--limit {n:?} is not a number"))?;
            }
            for (i, a) in args.iter().enumerate() {
                if a == "--trace" {
                    let kv = args.get(i + 1).ok_or(USAGE)?;
                    let (k, v) = kv.split_once('=').ok_or("--trace wants KEY=VALUE")?;
                    q.trace_filter.push((k.to_string(), Value::from(v)));
                }
            }
            let events = ds_events::query_events(&conn, &q).map_err(|e| e.to_string())?;
            println!(
                "{}",
                serde_json::to_string(&events).map_err(|e| e.to_string())?
            );
            Ok(())
        }
        _ => Err(USAGE.to_string()),
    }
}

fn main() -> ExitCode {
    match run(std::env::args().skip(1).collect()) {
        Ok(()) => ExitCode::SUCCESS,
        Err(msg) => {
            eprintln!("{msg}");
            ExitCode::from(2)
        }
    }
}
