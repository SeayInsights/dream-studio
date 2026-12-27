//! `ds-spool write --root DIR FILE|-` and `ds-spool ingest --root DIR --db FILE`.

use std::io::Read;
use std::path::PathBuf;
use std::process::ExitCode;

fn arg(args: &[String], name: &str) -> Option<String> {
    args.iter()
        .position(|a| a == name)
        .and_then(|i| args.get(i + 1))
        .cloned()
}

fn run(args: &[String]) -> Result<(), String> {
    let root = PathBuf::from(arg(args, "--root").ok_or("--root DIR is required")?);
    match args.first().map(String::as_str) {
        Some("write") => {
            let src = args.last().ok_or("an input file (or -) is required")?;
            let mut text = String::new();
            if src == "-" {
                std::io::stdin()
                    .read_to_string(&mut text)
                    .map_err(|e| e.to_string())?;
            } else {
                text = std::fs::read_to_string(src).map_err(|e| e.to_string())?;
            }
            let envelope: serde_json::Value =
                serde_json::from_str(&text).map_err(|e| e.to_string())?;
            let dest = ds_spool::write_event(&envelope, &root).map_err(|e| e.to_string())?;
            println!("{}", dest.display());
            Ok(())
        }
        Some("ingest") => {
            let db = PathBuf::from(arg(args, "--db").ok_or("--db FILE is required")?);
            let r = ds_spool::ingest_pending(&root, &db).map_err(|e| e.to_string())?;
            println!(
                "{{\"processed\": {}, \"failed\": {}, \"skipped\": {}, \"lock_error\": {}}}",
                r.processed, r.failed, r.skipped, r.lock_error
            );
            Ok(())
        }
        _ => Err("usage: ds-spool (write|ingest) --root DIR ...".into()),
    }
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    match run(&args) {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("ds-spool: {e}");
            ExitCode::FAILURE
        }
    }
}
