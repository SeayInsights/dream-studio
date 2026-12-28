//! Records, at build time, the newest migration this build ships.
//!
//! Python's commands open the authority with `_connect`, which runs `run_migrations`: a pending
//! migration is either APPLIED (released ones) or SKIPPED with a `RuntimeWarning` on standard
//! error (unreleased ones, on a live authority), and a database newer than the code raises. A
//! routed command can reproduce none of that, so it must know whether the authority is already
//! at the newest shipped migration; that needs the shipped list, which is the repository's
//! `core/event_store/migrations`. A build with no such directory records 0 and every routed
//! command then declines.

use std::path::PathBuf;
use std::{env, fs};

fn main() {
    let root = PathBuf::from(env::var("CARGO_MANIFEST_DIR").expect("manifest dir"));
    let dir = root.join("../../core/event_store/migrations");
    println!("cargo:rerun-if-changed={}", dir.display());

    let mut latest: i64 = 0;
    let mut unparsable = false;
    if let Ok(entries) = fs::read_dir(&dir) {
        for entry in entries.flatten() {
            let name = entry.file_name().to_string_lossy().into_owned();
            // Python: sorted(mdir.glob("[0-9]*.sql")), version = int(stem.split("_", 1)[0]).
            if !name.ends_with(".sql") || !name.starts_with(|c: char| c.is_ascii_digit()) {
                continue;
            }
            let stem = &name[..name.len() - ".sql".len()];
            match stem.split('_').next().and_then(|v| v.parse::<i64>().ok()) {
                Some(v) => latest = latest.max(v),
                None => unparsable = true,
            }
        }
    }
    if unparsable {
        // Python would raise on such a name; nothing here can answer for it.
        latest = 0;
    }
    let out = PathBuf::from(env::var("OUT_DIR").expect("out dir")).join("migrations.rs");
    fs::write(
        out,
        format!(
            "/// The newest shipped migration (0: none recorded).\n\
             pub const LATEST_MIGRATION: i64 = {latest};\n"
        ),
    )
    .expect("write migrations.rs");
}
