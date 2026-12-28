//! `ds-rs usage record` and `ds-rs gate record` through the command line, on a throwaway home.
//!
//! The commands' logic is compared with Python in `ds-doors/tests/telemetry_parity.rs`; this
//! checks the surface: the flags (a negative count is a value, not a flag), what is printed
//! where, the exit codes (0, 2 for a rejected report as in Python, 1 for a refusal), and that a
//! refusal writes nothing.

use std::path::{Path, PathBuf};
use std::process::{Command, Output};

use rusqlite::Connection;

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .unwrap()
}

struct Home {
    _dir: tempfile::TempDir,
    db: PathBuf,
    spool: PathBuf,
}

fn home() -> Home {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("state").join("studio.db");
    let spool = dir.path().join("events");
    ds_store::bootstrap_database(&db, &repo_root().join("core/event_store/migrations"), None)
        .unwrap();
    Home {
        _dir: dir,
        db,
        spool,
    }
}

fn run(h: &Home, command: &[&str], args: &[&str]) -> Output {
    Command::new(
        std::env::var_os("DS_CLI_BIN")
            .map_or_else(|| PathBuf::from(env!("CARGO_BIN_EXE_ds-rs")), PathBuf::from),
    )
    .env_remove("DREAM_STUDIO_DB_PATH")
    .env_remove("DREAM_STUDIO_HOME")
    .env_remove("DS_SPOOL_ROOT")
    .args(command)
    .args(["--db", h.db.to_str().unwrap()])
    .args(["--spool-root", h.spool.to_str().unwrap()])
    .args(args)
    .output()
    .unwrap()
}

fn text(b: &[u8]) -> String {
    String::from_utf8_lossy(b).into_owned()
}

fn events(h: &Home, event_type: &str) -> i64 {
    Connection::open(&h.db)
        .unwrap()
        .query_row(
            "SELECT COUNT(*) FROM ai_canonical_events WHERE event_type = ?",
            [event_type],
            |r| r.get(0),
        )
        .unwrap()
}

fn spool_files(h: &Home) -> usize {
    ["spool", "processing", "processed", "failed"]
        .iter()
        .map(|d| {
            std::fs::read_dir(h.spool.join(d))
                .map(|rd| rd.filter_map(|e| e.ok()).count())
                .unwrap_or(0)
        })
        .sum()
}

#[test]
fn usage_record_prices_stores_and_prints_one_line() {
    let h = home();
    let out = run(
        &h,
        &["usage", "record"],
        &[
            "--provider",
            "claude",
            "--model",
            "claude-sonnet-4-6",
            "--session",
            "sess",
            "--report-token",
            "tok",
            "--input",
            "10",
            "--output",
            "0",
        ],
    );
    assert_eq!(out.status.code(), Some(0), "{}", text(&out.stderr));
    assert_eq!(
        text(&out.stdout),
        "{\"event_id\": \"tok\", \"provider\": \"claude\", \"model\": \"claude-sonnet-4-6\", \
         \"session_id\": \"sess\", \"project_id\": null, \"input_tokens\": 10, \"output_tokens\": 0, \
         \"cost_usd\": 3e-05, \"cost_status\": \"priced\"}\n"
    );
    assert_eq!(events(&h, "token.consumed"), 1);
}

#[test]
fn a_rejected_report_exits_two_with_the_sentence_and_writes_nothing() {
    let h = home();
    let out = run(
        &h,
        &["usage", "record"],
        &[
            "--provider",
            "claude",
            "--model",
            "m",
            "--session",
            "s",
            "--report-token",
            "t",
            "--input",
            "-5",
            "--output",
            "1",
        ],
    );
    assert_eq!(out.status.code(), Some(2));
    assert_eq!(
        text(&out.stderr),
        "input tokens must be a non-negative integer\n"
    );
    assert_eq!(text(&out.stdout), "");
    assert_eq!(spool_files(&h), 0);
}

#[test]
fn a_report_token_that_is_a_path_is_refused_before_anything_is_written() {
    let h = home();
    let out = run(
        &h,
        &["usage", "record"],
        &[
            "--provider",
            "claude",
            "--model",
            "m",
            "--session",
            "s",
            "--report-token",
            "../x",
            "--input",
            "1",
            "--output",
            "1",
        ],
    );
    assert_eq!(out.status.code(), Some(1));
    assert!(text(&out.stderr).contains("not a plain file name"));
    assert_eq!(text(&out.stdout), "");
    assert_eq!(spool_files(&h), 0);
}

#[test]
fn gate_record_counts_stores_and_prints_one_line() {
    let h = home();
    let decisions = r#"[{"tool":"Read","argument_shape":"read_files","decision":"allow","owner_confirmed":false},{"tool":"Bash","argument_shape":"run_commands","decision":"deny","owner_confirmed":true}]"#;
    let out = run(
        &h,
        &["gate", "record"],
        &[
            "--session",
            "sess",
            "--report-token",
            "g-1",
            "--decisions",
            decisions,
            "--profile",
            "builder",
        ],
    );
    assert_eq!(out.status.code(), Some(0), "{}", text(&out.stderr));
    assert_eq!(
        text(&out.stdout),
        "{\"event_id\": \"g-1\", \"session_id\": \"sess\", \"project_id\": null, \
         \"profile\": \"builder\", \"allow_count\": 1, \"deny_count\": 1, \"ask_count\": 0, \
         \"owner_count\": 1}\n"
    );
    assert_eq!(events(&h, "session.gate.summary"), 1);
}

#[test]
fn a_rejected_gate_report_exits_two() {
    let h = home();
    let out = run(
        &h,
        &["gate", "record"],
        &["--session", "s", "--report-token", "g", "--decisions", "[]"],
    );
    assert_eq!(out.status.code(), Some(2));
    assert_eq!(
        text(&out.stderr),
        "a turn with no decisions is not recorded\n"
    );
    let out = run(
        &h,
        &["gate", "record"],
        &["--session", "s", "--report-token", "g", "--decisions", "{"],
    );
    assert_eq!(out.status.code(), Some(2));
    assert_eq!(text(&out.stderr), "decisions must be a JSON list\n");
    assert_eq!(spool_files(&h), 0);
}
