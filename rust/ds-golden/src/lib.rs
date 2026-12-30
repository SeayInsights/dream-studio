//! Frozen golden fixtures for the Rust parity tests.
//!
//! A parity test used to run the Python reference live and compare the port to it. That ties
//! the Rust tests to a Python interpreter and to the Python modules, which are what the cutover
//! removes. Now the reference output is recorded once, committed under `tests/golden/` of the
//! crate that owns the test, and the test compares the port to the file.
//!
//! One call does it all:
//!
//! ```ignore
//! let want = ds_golden::golden(env!("CARGO_MANIFEST_DIR"), "ingest_migrated", &inputs, |py| {
//!     /* run the Python reference with `py`, return what it produced */
//! });
//! assert_eq!(rust_output, want);
//! ```
//!
//! `DS_GOLDEN` selects what the call does:
//!
//! * unset: read the committed fixture. No Python is started.
//! * `record`: run the reference and overwrite the fixture (`rust/tools/regen-golden.sh`).
//! * `check`: run the reference and fail if the committed fixture differs from it. While the
//!   Python modules exist, CI uses this to catch a fixture gone stale.
//!
//! A fixture stores a digest of the inputs it was recorded for. A scenario edited without
//! re-recording fails on the digest instead of silently comparing against an old answer.

pub mod hermetic;

use std::path::{Path, PathBuf};

use serde_json::{json, Value};

/// What a `golden` call does, from `DS_GOLDEN`.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Mode {
    Replay,
    Record,
    Check,
}

pub fn mode() -> Mode {
    match hermetic::input("DS_GOLDEN").as_deref() {
        Some("record") => Mode::Record,
        Some("check") => Mode::Check,
        Some("") | None => Mode::Replay,
        Some(other) => panic!("DS_GOLDEN={other:?}: expected `record` or `check` (or unset)"),
    }
}

/// The repository root (this crate sits at `rust/ds-golden`), as a plain path.
///
/// `canonicalize` resolves `..` and links but on Windows answers an extended-length path
/// (`\\?\C:\...`). A root that carries that prefix leaks into whatever a test records from a
/// path under it, and a fixture recorded on Windows then differs from one recorded elsewhere.
pub fn repo_root() -> PathBuf {
    without_verbatim_prefix(
        &Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../..")
            .canonicalize()
            .expect("repo root"),
    )
}

/// `path` without the Windows extended-length prefix: `\\?\C:\x` is `C:\x` and
/// `\\?\UNC\host\share` is `\\host\share`. Any other path, which is every path on Linux and
/// macOS, comes back unchanged.
///
/// `without_verbatim` in `rust/ds-install/src/pypath.rs` is a deliberate twin of this function:
/// `ds-golden` is a dev-dependency only, so shipping code cannot depend on it. Change one, change both.
pub fn without_verbatim_prefix(path: &Path) -> PathBuf {
    let text = path.to_string_lossy();
    if let Some(rest) = text.strip_prefix(r"\\?\UNC\") {
        return PathBuf::from(format!(r"\\{rest}"));
    }
    match text.strip_prefix(r"\\?\") {
        Some(rest) => PathBuf::from(rest),
        None => path.to_path_buf(),
    }
}

/// The shipped migrations, which both the Python bootstrap and the Rust runner read.
pub fn migrations_dir() -> PathBuf {
    repo_root().join("core/event_store/migrations")
}

/// A database at the head schema, built by the Rust runner (no Python).
pub fn rust_bootstrap(db: &Path) {
    ds_store::bootstrap_database(db, &migrations_dir(), None).expect("rust bootstrap");
}

/// A live Python interpreter that can import the repository: only `record` and `check` need one.
pub struct Python {
    exe: String,
}

impl Python {
    fn locate() -> Python {
        let candidates = hermetic::input("DS_PYTHON")
            .into_iter()
            .chain(["python3", "python", "py"].map(String::from));
        let exe = candidates
            .into_iter()
            .find(|exe| {
                hermetic::command(exe)
                    .args([
                        "-c",
                        "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)",
                    ])
                    .output()
                    .map(|o| o.status.success())
                    .unwrap_or(false)
            })
            .expect("DS_GOLDEN=record|check needs a Python >= 3.11 (set DS_PYTHON)");
        Python { exe }
    }

    /// Run `code` with the repository importable; panics with stderr on failure.
    pub fn run(&self, code: &str, args: &[&str]) -> String {
        self.try_run(code, args)
            .unwrap_or_else(|e| panic!("the Python reference failed: {e}"))
    }

    /// Run `code`; `Err` carries stderr.
    pub fn try_run(&self, code: &str, args: &[&str]) -> Result<String, String> {
        self.try_run_env(code, args, &[])
    }

    /// `run` with extra environment variables (a reference that reads `DREAM_STUDIO_HOME` or
    /// `DREAM_STUDIO_DB_PATH`).
    pub fn run_env(&self, code: &str, args: &[&str], env: &[(&str, &str)]) -> String {
        self.try_run_env(code, args, env)
            .unwrap_or_else(|e| panic!("the Python reference failed: {e}"))
    }

    fn try_run_env(
        &self,
        code: &str,
        args: &[&str],
        env: &[(&str, &str)],
    ) -> Result<String, String> {
        let out = hermetic::command(&self.exe)
            .current_dir(repo_root())
            .env("PYTHONPATH", repo_root())
            .env("DREAM_STUDIO_CREATE_AUTHORITY", "1")
            .env("PYTHONIOENCODING", "utf-8")
            .envs(env.iter().copied())
            .args(["-c", code])
            .args(args)
            .output()
            .map_err(|e| e.to_string())?;
        if !out.status.success() {
            return Err(String::from_utf8_lossy(&out.stderr).into_owned());
        }
        Ok(String::from_utf8_lossy(&out.stdout).into_owned())
    }

    /// Run a repository script (a generator under `tools/`) and return its stdout.
    pub fn script(&self, path: &str, args: &[&str]) -> String {
        let out = hermetic::command(&self.exe)
            .current_dir(repo_root())
            .env("PYTHONIOENCODING", "utf-8")
            .arg(path)
            .args(args)
            .output()
            .expect("run script");
        assert!(
            out.status.success(),
            "{path}: {}",
            String::from_utf8_lossy(&out.stderr)
        );
        String::from_utf8(out.stdout).expect("script output is UTF-8")
    }

    /// A database at the head schema, built by Python's `bootstrap_database`.
    pub fn bootstrap(&self, db: &Path) {
        self.run(
            "import sys; from pathlib import Path; \
             from core.config.sqlite_bootstrap import bootstrap_database; \
             bootstrap_database(Path(sys.argv[1]))",
            &[db.to_str().expect("utf-8 path")],
        );
    }
}

/// FNV-1a, 64 bit, of the compact JSON of `inputs`: enough to notice an edited scenario.
pub fn digest(inputs: &Value) -> String {
    let mut h: u64 = 0xcbf29ce484222325;
    for b in serde_json::to_vec(inputs).expect("inputs serialise") {
        h ^= u64::from(b);
        h = h.wrapping_mul(0x100000001b3);
    }
    format!("{h:016x}")
}

fn fixture_path(crate_dir: &str, name: &str) -> PathBuf {
    Path::new(crate_dir)
        .join("tests")
        .join("golden")
        .join(format!("{name}.json"))
}

fn read_fixture(path: &Path, digest_now: &str) -> Value {
    let text = std::fs::read_to_string(path).unwrap_or_else(|e| {
        panic!(
            "golden fixture {} is missing ({e}); record it with rust/tools/regen-golden.sh",
            path.display()
        )
    });
    let doc: Value = serde_json::from_str(&text).expect("golden fixture is JSON");
    assert_eq!(
        doc["inputs_digest"],
        json!(digest_now),
        "{} was recorded for different inputs; the scenario changed. Re-record with \
         rust/tools/regen-golden.sh",
        path.display()
    );
    doc["output"].clone()
}

/// The Python reference's answer for `inputs`: from the committed fixture, or (when
/// `DS_GOLDEN` is `record` or `check`) from the live reference, which `reference` runs.
pub fn golden(
    crate_dir: &str,
    name: &str,
    inputs: &Value,
    reference: impl FnOnce(&Python) -> Value,
) -> Value {
    let path = fixture_path(crate_dir, name);
    let digest_now = digest(inputs);
    match mode() {
        Mode::Replay => read_fixture(&path, &digest_now),
        Mode::Record => {
            let output = reference(&Python::locate());
            let doc = json!({"reference": "python", "inputs_digest": digest_now, "output": output});
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            let mut text = serde_json::to_string_pretty(&doc).unwrap();
            text.push('\n');
            std::fs::write(&path, text).unwrap();
            output_of(&doc)
        }
        Mode::Check => {
            let output = reference(&Python::locate());
            let committed = read_fixture(&path, &digest_now);
            assert_eq!(
                committed,
                output,
                "{} is stale: the Python reference now answers differently. Re-record with \
                 rust/tools/regen-golden.sh and review the diff",
                path.display()
            );
            committed
        }
    }
}

fn output_of(doc: &Value) -> Value {
    doc["output"].clone()
}

/// Run `body` against the live reference only when `DS_GOLDEN=check`: for a check whose
/// committed side is a generated file (not a recorded answer).
pub fn when_checking(body: impl FnOnce(&Python)) {
    if mode() == Mode::Check {
        body(&Python::locate());
    }
}

/// Assert two JSON values are equal; on a difference name the first path that differs and
/// show both sides there, which a `assert_eq!` over a whole database dump does not.
pub fn assert_same(got: &Value, want: &Value, what: &str) {
    if let Some(at) = first_difference(got, want, String::new()) {
        panic!("{what}: the Rust output differs from the golden fixture at {at}");
    }
}

fn first_difference(got: &Value, want: &Value, path: String) -> Option<String> {
    match (got, want) {
        (Value::Object(g), Value::Object(w)) => {
            for (k, wv) in w {
                match g.get(k) {
                    None => return Some(format!("{path}/{k}: missing from the Rust output")),
                    Some(gv) => {
                        if let Some(d) = first_difference(gv, wv, format!("{path}/{k}")) {
                            return Some(d);
                        }
                    }
                }
            }
            g.keys()
                .find(|k| !w.contains_key(*k))
                .map(|k| format!("{path}/{k}: not in the fixture"))
        }
        (Value::Array(g), Value::Array(w)) => {
            for (i, (gv, wv)) in g.iter().zip(w).enumerate() {
                if let Some(d) = first_difference(gv, wv, format!("{path}[{i}]")) {
                    return Some(d);
                }
            }
            (g.len() != w.len()).then(|| {
                format!(
                    "{path}: {} entries in the Rust output, {} in the fixture",
                    g.len(),
                    w.len()
                )
            })
        }
        _ => (got != want).then(|| format!("{path}: rust {got} != fixture {want}")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_verbatim_drive_path_loses_its_prefix() {
        assert_eq!(
            without_verbatim_prefix(Path::new(r"\\?\C:\Users\Example\repo")),
            PathBuf::from(r"C:\Users\Example\repo")
        );
    }

    #[test]
    fn a_verbatim_unc_path_becomes_a_plain_unc_path() {
        assert_eq!(
            without_verbatim_prefix(Path::new(r"\\?\UNC\host\share\repo")),
            PathBuf::from(r"\\host\share\repo")
        );
    }

    #[test]
    fn every_other_path_is_returned_unchanged() {
        for plain in [
            "/home/Example/repo",
            "C:/x/repo",
            r"C:\x\repo",
            "rel/path",
            "",
        ] {
            assert_eq!(
                without_verbatim_prefix(Path::new(plain)),
                PathBuf::from(plain)
            );
        }
    }
}
