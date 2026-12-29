//! Containment, tested against real processes. The test binary is its own child: the helper
//! `child_entry` does nothing when run normally and, when `DS_NATIVE_CHILD` names a behaviour,
//! performs it instead of returning.

mod common;

use std::path::Path;
use std::time::{Duration, Instant};

use ds_native::contain::{run, run_merged, Limits};

/// The child side. `mode` is one of `exit7`, `sleep`, `spawn_grandchild <marker>`, `grandchild
/// <marker>`, `alloc`, `chatter`, `interleave`.
#[test]
fn child_entry() {
    let Ok(mode) = std::env::var("DS_NATIVE_CHILD") else {
        return;
    };
    let marker = std::env::var("DS_NATIVE_MARKER").unwrap_or_default();
    match mode.as_str() {
        "exit7" => std::process::exit(7),
        "sleep" => {
            std::thread::sleep(Duration::from_secs(60));
            std::process::exit(0)
        }
        "spawn_grandchild" => {
            // Start a grandchild that would write the marker in three seconds, then wait.
            let exe = std::env::current_exe().unwrap();
            common::hermetic::clean_command(exe)
                .args(["--exact", "child_entry", "--nocapture"])
                .env("DS_NATIVE_CHILD", "grandchild")
                .env("DS_NATIVE_MARKER", &marker)
                .spawn()
                .unwrap();
            std::thread::sleep(Duration::from_secs(60));
            std::process::exit(0)
        }
        "orphan_maker" => {
            // Start the same grandchild, then exit at once: the command finished, and left a
            // process behind.
            let exe = std::env::current_exe().unwrap();
            common::hermetic::clean_command(exe)
                .args(["--exact", "child_entry", "--nocapture"])
                .env("DS_NATIVE_CHILD", "grandchild")
                .env("DS_NATIVE_MARKER", &marker)
                .spawn()
                .unwrap();
            std::process::exit(0)
        }
        "grandchild" => {
            std::thread::sleep(Duration::from_secs(3));
            std::fs::write(&marker, b"survived").unwrap();
            std::process::exit(0)
        }
        "alloc" => {
            // 512 MiB, touched so it is really committed. Exit code 42 means the reservation was
            // refused, which is what a memory limit does.
            println!("started");
            let mut v: Vec<u8> = Vec::new();
            v.try_reserve_exact(512 << 20)
                .unwrap_or_else(|_| std::process::exit(42));
            v.resize(512 << 20, 1);
            println!("allocated {}", v.len());
            std::process::exit(0)
        }
        "interleave" => {
            // Alternating standard output and standard error, each line complete when written.
            for i in 0..50 {
                println!("out {i}");
                eprintln!("err {i}");
            }
            std::process::exit(3)
        }
        "chatter" => {
            for _ in 0..200_000 {
                println!("{}", "x".repeat(60));
                eprintln!("{}", "e".repeat(60));
            }
            std::process::exit(0)
        }
        other => panic!("unknown mode {other}"),
    }
}

fn child(mode: &str, marker: Option<&Path>) -> std::process::Command {
    let mut c = common::hermetic::clean_command(std::env::current_exe().unwrap());
    c.args(["--exact", "child_entry", "--nocapture"])
        .env("DS_NATIVE_CHILD", mode);
    if let Some(m) = marker {
        c.env("DS_NATIVE_MARKER", m);
    }
    c
}

fn limits(timeout_ms: u64) -> Limits {
    Limits {
        timeout: Duration::from_millis(timeout_ms),
        ..Limits::default()
    }
}

#[test]
fn a_command_that_finishes_reports_its_exit_code() {
    let out = run(child("exit7", None), &limits(20_000)).unwrap();
    assert_eq!(out.exit_code, Some(7), "{out:?}");
    assert!(!out.timed_out);
}

#[test]
fn a_command_that_overruns_is_killed_at_the_limit() {
    let started = Instant::now();
    let out = run(child("sleep", None), &limits(500)).unwrap();
    assert!(out.timed_out, "{out:?}");
    assert_ne!(out.exit_code, Some(0));
    assert!(
        started.elapsed() < Duration::from_secs(10),
        "took {:?}",
        started.elapsed()
    );
}

#[test]
fn the_whole_process_tree_dies_with_the_timeout() {
    let dir = tempfile::tempdir().unwrap();
    let marker = dir.path().join("grandchild-ran");
    let out = run(child("spawn_grandchild", Some(&marker)), &limits(1_500)).unwrap();
    assert!(out.timed_out, "{out:?}");
    // The grandchild would have written the marker three seconds after it started.
    std::thread::sleep(Duration::from_secs(4));
    assert!(
        !marker.exists(),
        "the grandchild outlived the contained command"
    );
}

#[test]
fn a_process_left_behind_by_a_command_that_finished_is_killed_too() {
    let dir = tempfile::tempdir().unwrap();
    let marker = dir.path().join("orphan-ran");
    let started = Instant::now();
    let out = run(child("orphan_maker", Some(&marker)), &limits(20_000)).unwrap();
    assert_eq!(out.exit_code, Some(0), "{out:?}");
    assert!(!out.timed_out);
    // Without the kill, the orphan still holds the output pipes and `run` waits for it.
    assert!(
        started.elapsed() < Duration::from_secs(3),
        "took {:?}",
        started.elapsed()
    );
    std::thread::sleep(Duration::from_secs(4));
    assert!(!marker.exists(), "the orphan outlived the command");
}

#[test]
fn output_is_captured_and_capped_without_blocking_the_child() {
    let l = Limits {
        timeout: Duration::from_secs(60),
        max_output_bytes: 1000,
        ..Limits::default()
    };
    let out = run(child("chatter", None), &l).unwrap();
    assert_eq!(
        out.exit_code,
        Some(0),
        "the child must not block on a full pipe"
    );
    assert_eq!(out.stdout.len(), 1000);
    assert_eq!(out.stderr.len(), 1000);
    assert!(String::from_utf8_lossy(&out.stdout).contains("xxxx"));
}

#[test]
#[cfg(not(target_os = "macos"))]
fn a_memory_limit_stops_a_command_that_allocates_past_it() {
    let l = Limits {
        timeout: Duration::from_secs(60),
        memory_bytes: Some(256 << 20),
        ..Limits::default()
    };
    let out = run(child("alloc", None), &l).unwrap();
    assert!(!out.timed_out, "{out:?}");
    let stdout = String::from_utf8_lossy(&out.stdout);
    assert!(
        stdout.contains("started"),
        "the child must have started: {out:?}"
    );
    assert_eq!(
        out.exit_code,
        Some(42),
        "the reservation must be refused: {out:?}"
    );
    assert!(!stdout.contains("allocated"));

    // The same command with no limit does allocate, so the limit is what stopped it.
    let free = run(child("alloc", None), &limits(60_000)).unwrap();
    assert_eq!(free.exit_code, Some(0), "{free:?}");
    assert!(String::from_utf8_lossy(&free.stdout).contains("allocated"));
}

#[test]
fn a_command_that_cannot_start_is_an_error_not_a_hang() {
    let err = run(
        common::hermetic::command("definitely-not-a-program-ds-native"),
        &limits(1000),
    );
    assert!(err.is_err());
}

#[test]
fn merged_output_keeps_standard_output_and_error_in_the_order_they_were_written() {
    let merged = run_merged(child("interleave", None), &limits(20_000)).unwrap();
    assert_eq!(merged.exit_code, Some(3), "{merged:?}");
    assert!(merged.stderr.is_empty(), "everything is on the one stream");
    let text = String::from_utf8_lossy(&merged.stdout);
    let lines: Vec<&str> = text
        .lines()
        .filter(|l| l.starts_with("out ") || l.starts_with("err "))
        .collect();
    let expected: Vec<String> = (0..50)
        .flat_map(|i| [format!("out {i}"), format!("err {i}")])
        .collect();
    assert_eq!(
        lines, expected,
        "interleaved, not one stream after the other"
    );

    // `run` keeps them apart, which is why the merged form exists.
    let split = run(child("interleave", None), &limits(20_000)).unwrap();
    assert!(!split.stderr.is_empty());
    assert!(!String::from_utf8_lossy(&split.stdout).contains("err 0"));
}

#[test]
fn merged_output_is_capped_without_blocking_the_child_and_a_timeout_still_kills_it() {
    let l = Limits {
        timeout: Duration::from_secs(60),
        max_output_bytes: 1000,
        ..Limits::default()
    };
    let out = run_merged(child("chatter", None), &l).unwrap();
    assert_eq!(out.exit_code, Some(0), "{out:?}");
    assert_eq!(out.stdout.len(), 1000);

    let slow = run_merged(child("sleep", None), &limits(500)).unwrap();
    assert!(slow.timed_out, "{slow:?}");
}
