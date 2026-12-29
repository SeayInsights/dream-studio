//! The Python door reference is a harness, and a harness that damages its own database is worse
//! than none: this checks the script, not the port.
//!
//! The reference used to let every projection tick open DuckDB's analytics store, and DuckDB
//! writes a progress bar to the standard-output handle it cached when a query runs for more
//! than two seconds. The script had pointed fd 1 at stderr with `dup2`; on Windows that closed
//! the handle, the number was reused for the next file the process opened (the authority or
//! its WAL), and the bar's bytes were written into it. The tests that ran under load failed
//! with `database disk image is malformed`, `file is not a database`, or compared a reference
//! that had silently lost a transaction. It needs a loaded machine, so the guard here is not a
//! retry or a timing: the reference must never open the store at all.
//!
//! The expected answer is a fixture like every other; `DS_GOLDEN=check` (CI) runs the script.

mod common;

use ds_golden::golden;
use serde_json::{json, Value};

#[test]
fn the_reference_never_opens_the_analytics_store_or_touches_fd_one() {
    let long =
        "A work order that is described at greater length than the floor the admission rules ask.";
    let mut steps = common::seed_project("p1", None);
    for (n, title) in ["t", "u"].into_iter().enumerate() {
        steps.push(json!({
            "kind": "door", "name": "create", "at": format!("2030-01-01T00:00:0{}+00:00", n + 1),
            "project": "p1", "milestone": "m-p1", "title": title, "description": long,
        }));
    }
    let scenario = json!({ "steps": steps });
    let got = golden(
        env!("CARGO_MANIFEST_DIR"),
        "reference_no_analytics",
        &scenario,
        |py| {
            let (printed, (_guard, home)) =
                common::run_reference(py, common::DOOR_REFERENCE, &scenario);
            // Stdout is the one document and nothing else.
            let doc: Value = serde_json::from_str(&printed)
                .unwrap_or_else(|e| panic!("stdout is one JSON document: {e}: {printed:.300}"));
            let db = rusqlite::Connection::open(home.join("state").join("studio.db")).unwrap();
            let events: i64 = db
                .query_row("SELECT COUNT(*) FROM business_canonical_events", [], |r| {
                    r.get(0)
                })
                .unwrap();
            json!({
                "steps": doc["steps"].as_array().map(|s| s.len()),
                // The doors ran, so a tick ran with them.
                "events_written": events >= 2,
                "analytics_store": home.join("state").join("aggregate_metrics.db").exists(),
                "extension_dir": home.join("duckdb_extensions").exists(),
            })
        },
    );
    assert_eq!(got["steps"], json!(2));
    assert_eq!(got["events_written"], json!(true));
    assert_eq!(got["analytics_store"], json!(false));
    assert_eq!(got["extension_dir"], json!(false));
}

/// `canonicalize` hands back a Windows extended-length path (`\\?\C:\...`); a golden recorded
/// from a path derived from the root would then differ by platform. The root is a plain path.
#[test]
fn repo_root_has_no_extended_length_prefix() {
    let root = ds_golden::repo_root();
    let text = root.to_string_lossy();
    assert!(
        !text.starts_with(r"\\?\") && !text.starts_with("//?/"),
        "repo_root() is an extended-length path: {text}"
    );
    assert!(root.join("core/event_store/migrations").is_dir(), "{text}");
}
