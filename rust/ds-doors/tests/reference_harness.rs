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

use ds_golden::{golden, hermetic};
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

/// A test must give the same answer in any developer shell. `ds_golden::hermetic` is how: a
/// command a test starts gets no `DS_*`, `GIT_*`, `DREAM_STUDIO_*` or `CLAUDE*` variable it was
/// not given on purpose, and the test process itself is scrubbed of them with the sanctioned
/// inputs (`DS_PYTHON` ...) kept readable through `input`. Proven on real processes: this test
/// binary is started with a polluted environment, the way a git hook or a developer shell
/// starts it, and reports what it can see.
const PROBE: &str = "the_helper_probe";

/// What a child of this binary was started with: the pollution a hook or a shell would hand it.
fn polluted_child(mode: &str) -> std::process::Command {
    let mut cmd = hermetic::clean_command(std::env::current_exe().unwrap());
    cmd.args(["--exact", PROBE, "--nocapture"])
        .env("HELPER_PROBE_MODE", mode)
        .env("GIT_DIR", "bogus-git-dir")
        .env("GIT_WORK_TREE", "bogus-work-tree")
        .env("GIT_INDEX_FILE", "bogus-index")
        .env("DS_ROUTER_PYTHON", "bogus-router-python")
        .env("DS_PYTHON", "the-interpreter-a-test-may-be-given")
        .env("DREAM_STUDIO_HOME", "bogus-home")
        .env("CLAUDE_CODE", "1");
    cmd
}

fn polluted_names_in_this_process() -> Vec<String> {
    let mut seen: Vec<String> = hermetic::polluted_here()
        .into_iter()
        .map(|k| k.to_string_lossy().into_owned())
        .collect();
    seen.sort();
    seen
}

/// The child side: does nothing unless the parent asked for a mode.
#[test]
fn the_helper_probe() {
    let Ok(mode) = std::env::var("HELPER_PROBE_MODE") else {
        return;
    };
    match mode.as_str() {
        // The process scrub: nothing polluted is left, the one input still reads.
        "scrub" => {
            hermetic::scrub_process();
            println!("PROBE-SEEN {:?}", polluted_names_in_this_process());
            println!("PROBE-INPUT {:?}", hermetic::input("DS_PYTHON"));
        }
        // The command helper: a grandchild started from a process that still holds the
        // pollution (this one never scrubbed) is told about none of it.
        "command" => {
            let out = hermetic::clean_command(std::env::current_exe().unwrap())
                .args(["--exact", PROBE, "--nocapture"])
                .env("HELPER_PROBE_MODE", "report")
                .output()
                .unwrap();
            print!("{}", String::from_utf8_lossy(&out.stdout));
        }
        "report" => println!("PROBE-SEEN {:?}", polluted_names_in_this_process()),
        other => panic!("unknown mode {other}"),
    }
}

fn probe_lines(mode: &str) -> Vec<String> {
    let out = polluted_child(mode).output().unwrap();
    assert!(
        out.status.success(),
        "{mode}: {}",
        String::from_utf8_lossy(&out.stderr)
    );
    String::from_utf8_lossy(&out.stdout)
        .lines()
        .filter(|l| l.starts_with("PROBE-"))
        .map(String::from)
        .collect()
}

#[test]
fn the_helper_clears_ds_and_git_variables() {
    // The child really was handed the pollution: without the helper's scrub it holds all of it.
    // (`report` is the grandchild mode run directly, with no clean in between.)
    let handed = polluted_child("report").output().unwrap();
    let handed = String::from_utf8_lossy(&handed.stdout);
    for name in [
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "DS_ROUTER_PYTHON",
        "DS_PYTHON",
        "DREAM_STUDIO_HOME",
        "CLAUDE_CODE",
    ] {
        assert!(
            handed.contains(name),
            "the probe child lacks {name}: {handed}"
        );
    }

    // scrub_process: nothing polluted survives in the process, and an input is still readable.
    assert_eq!(
        probe_lines("scrub"),
        [
            "PROBE-SEEN []".to_string(),
            "PROBE-INPUT Some(\"the-interpreter-a-test-may-be-given\")".to_string(),
        ]
    );

    // command: a process started by the helper from a polluted one sees none of it.
    assert_eq!(probe_lines("command"), ["PROBE-SEEN []".to_string()]);
}

/// A variable that is not in `INPUTS` cannot be read through the helper, so a new dependency
/// on the shell has to be written down where the reason sits.
#[test]
fn an_input_the_helper_does_not_list_is_refused() {
    let refused = std::panic::catch_unwind(|| hermetic::input("DS_ACTIVE_TASK_PATH"));
    assert!(refused.is_err());
}
