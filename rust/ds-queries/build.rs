//! Records, at build time, which migrations this build ships: their versions and the
//! `.released_version` sentinel.
//!
//! Python's read commands open the authority with `_connect`, which APPLIES any pending
//! released migration before it reads (and refuses a database newer than the code). A Rust
//! read must therefore know whether Python would have changed the database first, and
//! decline when it would; that needs the shipped migration list, which is the repository's
//! `core/event_store/migrations`. A build with no such directory records an empty list and
//! every query then declines.

use std::path::PathBuf;
use std::{env, fs};

fn main() {
    let root = PathBuf::from(env::var("CARGO_MANIFEST_DIR").expect("manifest dir"));
    let dir = root.join("../../core/event_store/migrations");
    println!("cargo:rerun-if-changed={}", dir.display());

    let mut versions: Vec<i64> = Vec::new();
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
                Some(v) => versions.push(v),
                None => unparsable = true,
            }
        }
    }
    if unparsable {
        // Python would raise on such a name; nothing here can answer for it.
        versions.clear();
    }
    versions.sort_unstable();
    let latest = versions.last().copied().unwrap_or(0);
    // shipped_released_version(): the file's integer, else (absent or unreadable) the latest.
    let released = fs::read_to_string(dir.join(".released_version"))
        .ok()
        .and_then(|t| t.trim().parse::<i64>().ok())
        .unwrap_or(latest);

    let list: Vec<String> = versions.iter().map(i64::to_string).collect();
    let out = PathBuf::from(env::var("OUT_DIR").expect("out dir")).join("migrations.rs");
    fs::write(
        out,
        format!(
            "/// Versions of the shipped migrations, ascending.\n\
             pub const VERSIONS: &[i64] = &[{}];\n\
             /// `shipped_released_version()`.\n\
             pub const SHIPPED_RELEASED: i64 = {released};\n",
            list.join(", ")
        ),
    )
    .expect("write migrations.rs");
}
