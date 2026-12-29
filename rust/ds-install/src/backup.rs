//! `ds backup`, `ds restore-check` and `ds restore`: Python's `core/installed_productization_backup.py`.
//!
//! These protect the SQLite authority and the files database of one home. Every function returns
//! the document Python's CLI prints and takes the clock as an argument, so a test can pin the
//! timestamp the backup id and the manifest carry.
//!
//! The port declines ([`Declined`]) in the situations where Python would raise (a traceback and
//! a non-zero exit, after having done part of the work), and it checks for them BEFORE it writes
//! anything: an authority path that exists but is not a file, a sidecar that is a directory, a
//! backup that holds the very file it would restore over. Python's answer there is not a
//! document, so there is nothing to be identical to, and the caller hands the line to Python.

use std::fs;
use std::path::{Path, PathBuf};
use std::time::SystemTime;

use ds_events::writer::isoformat;
use serde_json::{json, Map, Value};

use crate::pypath::resolve;

/// The state-tier databases a restore replaces, in Python's order.
pub const RESTORABLE_STATE_FILES: [&str; 2] = ["studio.db", "files.db"];

/// The highest migration version this binary was built with (`DS_LATEST_MIGRATION_VERSION`).
pub const LATEST_MIGRATION_VERSION: i64 = {
    // A `const` cannot parse at this edition without a helper; do it digit by digit.
    let digits = env!("DS_LATEST_MIGRATION_VERSION").as_bytes();
    let mut value: i64 = 0;
    let mut i = 0;
    while i < digits.len() {
        value = value * 10 + (digits[i] - b'0') as i64;
        i += 1;
    }
    value
};

/// Why a command was not answered: only Python can answer it.
#[derive(Debug, PartialEq, Eq)]
pub struct Declined(pub String);

/// An instant: whole seconds since the epoch and microseconds.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Clock {
    pub secs: i64,
    pub micros: u32,
}

impl Clock {
    pub fn now() -> Clock {
        let d = SystemTime::now()
            .duration_since(SystemTime::UNIX_EPOCH)
            .unwrap_or_default();
        Clock {
            secs: d.as_secs() as i64,
            micros: d.subsec_micros(),
        }
    }

    /// `datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")`.
    pub fn slug(self) -> String {
        let iso = isoformat(self.secs, 0); // 2026-12-28T12:00:00+00:00
        let stamp: String = iso[..19]
            .chars()
            .filter(|c| !matches!(c, '-' | ':'))
            .collect();
        format!("{stamp}Z")
    }

    /// `datetime.now(UTC).isoformat()`.
    pub fn isoformat(self) -> String {
        isoformat(self.secs, self.micros)
    }
}

/// The home as Python resolves it, and the paths below it the commands read.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RuntimePaths {
    pub home: PathBuf,
}

impl RuntimePaths {
    pub fn sqlite_path(&self) -> PathBuf {
        self.home.join("state").join("studio.db")
    }
}

/// `resolve_installed_runtime_paths(dream_studio_home=home)`.
pub fn runtime_paths(home: &Path, cwd: &Path) -> Result<RuntimePaths, Declined> {
    let home = resolve(home, cwd).ok_or_else(|| Declined(format!("home {}", home.display())))?;
    Ok(RuntimePaths { home })
}

fn text(path: &Path) -> String {
    path.to_string_lossy().into_owned()
}

fn io(error: std::io::Error) -> Failed {
    Failed(error.to_string())
}

/// An I/O error part-way: Python raises, the command exits 1 with nothing on stdout.
#[derive(Debug, PartialEq, Eq)]
pub struct Failed(pub String);

/// What a command did not return as a document.
#[derive(Debug, PartialEq, Eq)]
pub enum Unanswered {
    Declined(Declined),
    Failed(Failed),
}

impl From<Declined> for Unanswered {
    fn from(d: Declined) -> Self {
        Unanswered::Declined(d)
    }
}

impl From<Failed> for Unanswered {
    fn from(f: Failed) -> Self {
        Unanswered::Failed(f)
    }
}

/// `shutil.copy2`: the bytes, the permission bits and the access and modification times.
fn copy2(from: &Path, to: &Path) -> Result<(), Failed> {
    fs::copy(from, to).map_err(io)?;
    let meta = fs::metadata(from).map_err(io)?;
    let mut times = fs::FileTimes::new();
    if let Ok(accessed) = meta.accessed() {
        times = times.set_accessed(accessed);
    }
    if let Ok(modified) = meta.modified() {
        times = times.set_modified(modified);
    }
    let file = fs::OpenOptions::new().write(true).open(to).map_err(io)?;
    file.set_times(times).map_err(io)?;
    Ok(())
}

fn write_json(path: &Path, doc: &Value) -> Result<(), Failed> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).map_err(io)?;
    }
    let mut body = crate::pyfmt::dumps_sorted(doc);
    body.push('\n');
    // `Path.write_text` is a text-mode write: on Windows every `\n` lands as `\r\n`.
    if cfg!(windows) {
        body = body.replace('\n', "\r\n");
    }
    fs::write(path, body).map_err(io)
}

fn manifest(paths: &RuntimePaths, backup_id: &str, now: Clock) -> Value {
    json!({
        "backup_id": backup_id,
        "source_home": text(&paths.home),
        "sqlite_path": text(&paths.sqlite_path()),
        "created_at": now.isoformat(),
        "schema_version": LATEST_MIGRATION_VERSION,
        "restore_requires_operator_approval": true,
    })
}

/// A backup directory argument: `backup_dir or <home>/backups`, resolved. Empty is unset.
fn backup_target(
    backup_dir: Option<&str>,
    default: &Path,
    cwd: &Path,
) -> Result<PathBuf, Declined> {
    let chosen = match backup_dir {
        Some(dir) if !dir.is_empty() => PathBuf::from(dir),
        _ => default.to_path_buf(),
    };
    resolve(&chosen, cwd).ok_or_else(|| Declined(format!("backup dir {}", chosen.display())))
}

/// `backup_runtime`: plan a backup, or (`execute`) write it.
pub fn backup_runtime(
    home: &Path,
    backup_dir: Option<&str>,
    execute: bool,
    cwd: &Path,
    now: Clock,
) -> Result<Value, Unanswered> {
    let paths = runtime_paths(home, cwd)?;
    let target_dir = backup_target(backup_dir, &paths.home.join("backups"), cwd)?;
    let backup_id = format!("backup-{}", now.slug());
    let sqlite = paths.sqlite_path();
    let sqlite_exists = sqlite.exists();
    if execute && sqlite_exists && !sqlite.is_file() {
        return Err(Declined(format!("{} is not a file", sqlite.display())).into());
    }
    let (status, backup_path) = if execute {
        let target = target_dir.join(&backup_id);
        fs::create_dir_all(&target).map_err(io)?;
        if sqlite_exists {
            copy2(&sqlite, &target.join("studio.db"))?;
        }
        write_json(
            &target.join("backup-manifest.json"),
            &manifest(&paths, &backup_id, now),
        )?;
        ("created", text(&target))
    } else {
        ("planned", text(&target_dir.join(&backup_id)))
    };
    Ok(json!({
        "model_name": "dream_studio_runtime_backup",
        "status": status,
        "backup_id": backup_id,
        "backup_path": backup_path,
        "sqlite_exists": sqlite_exists,
        "execute": execute,
        "destructive": false,
        "runtime_state_write": execute,
        "live_state_mutation": false,
        "requires_operator_approval_for_live_home": execute,
    }))
}

/// `restore_runtime_check`: can this backup be restored? Nothing is read but file existence.
pub fn restore_runtime_check(
    home: &Path,
    backup_path: &Path,
    cwd: &Path,
) -> Result<Value, Declined> {
    let paths = runtime_paths(home, cwd)?;
    let backup = resolve(backup_path, cwd)
        .ok_or_else(|| Declined(format!("backup path {}", backup_path.display())))?;
    Ok(check_document(&paths, &backup))
}

fn check_document(paths: &RuntimePaths, backup: &Path) -> Value {
    let sqlite_backup = backup.join("studio.db");
    let manifest = backup.join("backup-manifest.json");
    json!({
        "model_name": "dream_studio_runtime_restore_check",
        "backup_path": text(backup),
        "target_home": text(&paths.home),
        "backup_exists": backup.exists(),
        "sqlite_backup_exists": sqlite_backup.exists(),
        "manifest_exists": manifest.exists(),
        "restore_ready": backup.exists() && sqlite_backup.exists(),
        "restore_executed": false,
        "destructive": false,
        "requires_operator_approval": true,
    })
}

/// `restore_runtime`: dry-run by default; `execute` takes a pre-restore backup of the current
/// state, then replaces the state databases from `backup_path`.
pub fn restore_runtime(
    home: &Path,
    backup_path: &Path,
    backup_dir: Option<&str>,
    execute: bool,
    force: bool,
    cwd: &Path,
    now: Clock,
) -> Result<Value, Unanswered> {
    let paths = runtime_paths(home, cwd)?;
    let state_dir = paths.home.join("state");
    let backup = resolve(backup_path, cwd)
        .ok_or_else(|| Declined(format!("backup path {}", backup_path.display())))?;
    let check = check_document(&paths, &backup);
    let ready = check["restore_ready"].as_bool().unwrap_or(false);
    let restorable: Vec<&str> = RESTORABLE_STATE_FILES
        .iter()
        .copied()
        .filter(|name| backup.join(name).is_file())
        .collect();

    let mut result = Map::new();
    for (key, value) in [
        ("model_name", json!("dream_studio_runtime_restore")),
        ("backup_path", json!(text(&backup))),
        ("target_home", json!(text(&paths.home))),
        ("execute", json!(execute)),
        ("force", json!(force)),
        ("restore_check", check),
        ("restore_ready", json!(ready)),
        ("restorable_files", json!(restorable)),
        ("pre_restore_backup_path", Value::Null),
        ("restored_files", json!([])),
        ("restore_executed", json!(false)),
        ("requires_operator_approval", json!(true)),
    ] {
        result.insert(key.to_string(), value);
    }

    if !ready && !force {
        result.insert("status".into(), json!("refused"));
        result.insert(
            "error".into(),
            json!(
                "Backup is not restore-ready (missing backup dir or studio.db). \
                 Use --force to override."
            ),
        );
        return Ok(Value::Object(result));
    }
    if !execute {
        result.insert("status".into(), json!("planned"));
        return Ok(Value::Object(result));
    }

    // Everything Python would raise on is looked for before the first write.
    for name in &restorable {
        let target = state_dir.join(name);
        if let (Some(a), Some(b)) = (resolve(&backup.join(name), cwd), resolve(&target, cwd)) {
            if a == b {
                return Err(Declined(format!("{name} would be restored over itself")).into());
            }
        }
        for sidecar in [
            target.clone(),
            state_dir.join(format!("{name}-wal")),
            state_dir.join(format!("{name}-shm")),
        ] {
            if sidecar.exists() && !sidecar.is_file() {
                return Err(Declined(format!("{} is not a file", sidecar.display())).into());
            }
        }
    }
    let default_root = {
        let name = paths
            .home
            .file_name()
            .ok_or_else(|| Declined("the home has no name".to_string()))?;
        let mut leaf = name.to_os_string();
        leaf.push("-restore-backups");
        paths
            .home
            .parent()
            .ok_or_else(|| Declined("the home has no parent".to_string()))?
            .join(leaf)
    };
    let backup_root = backup_target(backup_dir, &default_root, cwd)?;

    // The pre-restore backup of the CURRENT state comes first, so the restore is reversible.
    let pre = backup_runtime(&paths.home, Some(&text(&backup_root)), true, cwd, now)?;
    result.insert("pre_restore_backup_path".into(), pre["backup_path"].clone());

    fs::create_dir_all(&state_dir).map_err(io)?;
    let mut restored: Vec<&str> = Vec::new();
    for name in &restorable {
        let target = state_dir.join(name);
        for sidecar in [
            target.clone(),
            state_dir.join(format!("{name}-wal")),
            state_dir.join(format!("{name}-shm")),
        ] {
            if sidecar.exists() {
                fs::remove_file(&sidecar).map_err(io)?;
            }
        }
        copy2(&backup.join(name), &target)?;
        restored.push(name);
    }
    result.insert("restored_files".into(), json!(restored));
    result.insert("restore_executed".into(), json!(true));
    result.insert("status".into(), json!("restored"));
    Ok(Value::Object(result))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_slug_and_the_manifest_time_are_python_s() {
        // 2026-12-28T12:34:56.000789Z
        let now = Clock {
            secs: 1_798_461_296,
            micros: 789,
        };
        assert_eq!(now.isoformat(), "2026-12-28T12:34:56.000789+00:00");
        assert_eq!(now.slug(), "20261228T123456Z");
        assert_eq!(
            Clock {
                secs: 1_798_461_296,
                micros: 0
            }
            .isoformat(),
            "2026-12-28T12:34:56+00:00"
        );
    }

    #[test]
    fn the_built_in_schema_version_is_the_newest_shipped_migration() {
        let shipped = std::fs::read_dir(
            Path::new(env!("CARGO_MANIFEST_DIR")).join("../../core/event_store/migrations"),
        )
        .unwrap()
        .filter_map(|e| {
            let name = e.unwrap().file_name().to_string_lossy().into_owned();
            let stem = name.strip_suffix(".sql")?.to_string();
            stem.split('_').next()?.parse::<i64>().ok()
        })
        .max()
        .unwrap();
        assert_eq!(LATEST_MIGRATION_VERSION, shipped);
    }
}
