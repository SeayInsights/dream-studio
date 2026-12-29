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
        return Err(String::from_utf8_lossy(&out.stderr).into_owned());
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
