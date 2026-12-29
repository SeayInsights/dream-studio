//! Records the highest shipped migration version at build time.
//!
//! `ds backup` writes it into the backup manifest (`schema_version`); Python reads it from the
//! migrations directory of the code it runs. The binary has no source tree beside it, so it
//! carries the number of the migrations it was built with. `self-install` builds both from one
//! commit, which is what keeps the two equal.

use std::path::Path;

fn main() {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../core/event_store/migrations");
    println!("cargo:rerun-if-changed={}", dir.display());
    let mut latest: i64 = 0;
    if let Ok(entries) = std::fs::read_dir(&dir) {
        for entry in entries.flatten() {
            let path = entry.path();
            let name = entry.file_name().to_string_lossy().into_owned();
            let starts_with_digit = name.chars().next().is_some_and(|c| c.is_ascii_digit());
            if !path.is_file()
                || !starts_with_digit
                || path.extension().and_then(|e| e.to_str()) != Some("sql")
            {
                continue;
            }
            let stem = path.file_stem().and_then(|s| s.to_str()).unwrap_or("");
            let head = stem.split('_').next().unwrap_or("");
            let version: i64 = head
                .parse()
                .unwrap_or_else(|_| panic!("migration file {name} has no numeric version prefix"));
            latest = latest.max(version);
        }
    }
    println!("cargo:rustc-env=DS_LATEST_MIGRATION_VERSION={latest}");
}
