//! Shared harness: the repository, a usable Python, a migrated authority.

#![allow(dead_code)]

use std::path::{Path, PathBuf};

pub fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .expect("repo root")
}

fn python() -> Option<String> {
    let candidates = ds_golden::hermetic::input("DS_PYTHON")
        .into_iter()
        .chain(["python3", "python", "py"].map(String::from));
    candidates.into_iter().find(|exe| {
        ds_golden::hermetic::command(exe)
            .args([
                "-c",
                "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)",
            ])
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false)
    })
}

/// Name an exit code that no test runner returns as a verdict.
///
/// On Windows that is an NTSTATUS error: severity bits set, `0xC0000000..=0xFFFFFFFE`, plus the
/// breakpoint `0x80000003`. `0xFFFFFFFF` is `exit(-1)`, an ordinary verdict, and a small negative
/// number is the same 32 bits seen as an `i32`, never a signal. On Unix the executor records a
/// signal as `-N`, and a large positive number is nothing a process can return.
pub fn describe_exit(code: i64) -> Option<String> {
    describe_exit_on(cfg!(windows), code)
}

/// [`describe_exit`] for either platform, so both are testable from one.
pub fn describe_exit_on(windows: bool, code: i64) -> Option<String> {
    if !windows {
        return (-64..0)
            .contains(&code)
            .then(|| format!("killed by signal {}", -code));
    }
    if code < i64::from(i32::MIN) || code > i64::from(u32::MAX) {
        return None;
    }
    let raw = code as u32;
    let name = match raw {
        0x8000_0003 => "STATUS_BREAKPOINT",
        0xC000_0005 => "STATUS_ACCESS_VIOLATION",
        0xC000_00FD => "STATUS_STACK_OVERFLOW",
        0xC000_0142 => "STATUS_DLL_INIT_FAILED",
        0xC000_013A => "STATUS_CONTROL_C_EXIT",
        0xC000_0374 => "STATUS_HEAP_CORRUPTION",
        0xC000_0409 => "STATUS_STACK_BUFFER_OVERRUN",
        0xC000_0000..=0xFFFF_FFFE => "an NTSTATUS error",
        _ => return None,
    };
    Some(format!("exit status {raw:#010X} ({name})"))
}

/// One line per checked command in `doc` (an executor's `{title: [check, ...]}` result) whose
/// process crashed, naming the raw status and which executor started it. The test binary was
/// still running to read the result, so the process that died is the child, never the test.
pub fn crash_notes(side: &str, doc: &serde_json::Value) -> Vec<String> {
    let mut notes = Vec::new();
    let Some(tasks) = doc.as_object() else {
        return notes;
    };
    for (title, checks) in tasks {
        for check in checks.as_array().into_iter().flatten() {
            let code = check.get("exit_code").and_then(|c| c.as_i64());
            if let Some(what) = code.and_then(describe_exit) {
                notes.push(format!(
                    "{side}: the command of task {title} ended with {what} (raw exit_code {}). \
                     That is a crash of the child process; the test binary itself survived to \
                     report it.",
                    code.unwrap_or_default()
                ));
            }
        }
    }
    notes
}

/// `status` for a message: the raw code, named when it is a crash.
pub fn exit_note(status: std::process::ExitStatus) -> String {
    match status.code() {
        Some(code) => {
            describe_exit(i64::from(code)).unwrap_or_else(|| format!("exit status {code}"))
        }
        None => "no exit code (ended by a signal)".to_string(),
    }
}

/// Run `code` under Python from the repository root, with `core` importable.
pub fn py(exe: &str, code: &str, args: &[&str]) -> Result<String, String> {
    let out = ds_golden::hermetic::command(exe)
        .current_dir(repo_root())
        .env("PYTHONPATH", repo_root())
        .env("DREAM_STUDIO_CREATE_AUTHORITY", "1")
        .env("PYTHONIOENCODING", "utf-8")
        .args(["-c", code])
        .args(args)
        .output()
        .map_err(|e| e.to_string())?;
    if !out.status.success() {
        return Err(format!(
            "{}\n[the Python child ended with {}; the test binary survived to report it]",
            String::from_utf8_lossy(&out.stderr),
            exit_note(out.status)
        ));
    }
    Ok(String::from_utf8_lossy(&out.stdout).into_owned())
}

/// A Python that can import `core`, or `None` after saying why the test is skipped.
pub fn usable_python() -> Option<String> {
    let Some(exe) = python() else {
        eprintln!("skipped: no Python >= 3.11 on PATH (set DS_PYTHON)");
        return None;
    };
    match py(&exe, "import core.work_orders.verify_executor", &[]) {
        Ok(_) => Some(exe),
        Err(e) if e.contains("ModuleNotFoundError") => {
            eprintln!("skipped: {exe} cannot import the dream-studio packages: {e}");
            None
        }
        Err(e) => panic!("python import failed: {e}"),
    }
}

/// Can `exe -m pytest` run here?
pub fn has_pytest(exe: &str) -> bool {
    ds_golden::hermetic::command(exe)
        .args(["-m", "pytest", "--version"])
        .output()
        .map(|o| o.status.success())
        .unwrap_or(false)
}

/// A head-schema authority at `dir/studio.db`, built with the Rust runner (itself compared with
/// Python's in `ds-store/tests/parity.rs`).
pub fn head_db(dir: &Path) -> PathBuf {
    let db = dir.join("studio.db");
    let migrations = repo_root().join("core/event_store/migrations");
    ds_store::bootstrap_database(&db, &migrations, None).unwrap();
    db
}

/// The interpreter as a `cmd:` TEST-CHECK writes it: shlex-safe on every platform.
pub fn cmd_python(exe: &str) -> String {
    if exe.contains(['/', '\\']) {
        format!("\"{}\"", exe.replace('\\', "/"))
    } else {
        exe.to_string()
    }
}
