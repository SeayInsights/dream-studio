//! `ds restore-check --backup-path P` and `ds backup [--backup-dir D]` (the plan, not
//! `--execute`): `interfaces/cli/commands/system_lifecycle.py` over
//! `core/installed_productization_backup.py`.
//!
//! Both need `--home` (Python refuses without it: `_require_home_for_install`), and neither
//! prints anything that depends on where the Python code is installed. `backup --execute`
//! writes a manifest that carries `latest_migration_version()`, a count taken from the
//! migrations shipped beside the Python code, so it is declined; so is everything not carried
//! exactly (`restore`, which shares the module, is not ported).

use std::path::{Component, Path, PathBuf};

use ds_authority::pyjson::PyJson;

use crate::args::{flag, parse, value};
use crate::pyout::{dict, dumps, printed, string};
use crate::{absolute, Answer, Ctx};

/// `Path(p).resolve()` for a path that may not exist (`strict=False`): made absolute, `.` and
/// `..` collapsed, and the part that exists resolved through links (no `\\?\` prefix), the
/// rest kept as written. Links before a `..` are not followed first, as Python would.
pub fn resolve_lenient(p: &Path, cwd: &Path) -> PathBuf {
    let abs = absolute(&p.to_string_lossy(), cwd);
    let mut normal = PathBuf::new();
    for component in abs.components() {
        match component {
            Component::ParentDir => {
                normal.pop();
            }
            Component::CurDir => {}
            other => normal.push(other.as_os_str()),
        }
    }
    // The longest ancestor that exists, resolved; the remainder appended as written.
    let mut existing = normal.clone();
    let mut tail: Vec<std::ffi::OsString> = Vec::new();
    while !existing.exists() {
        match (
            existing.file_name().map(|n| n.to_owned()),
            existing.parent(),
        ) {
            (Some(name), Some(parent)) => {
                tail.push(name);
                existing = parent.to_path_buf();
            }
            _ => return normal,
        }
    }
    let mut resolved = std::fs::canonicalize(&existing).unwrap_or(existing);
    let text = resolved.to_string_lossy().into_owned();
    if let Some(rest) = text.strip_prefix(r"\\?\") {
        resolved = match rest.strip_prefix(r"UNC\") {
            Some(unc) => PathBuf::from(format!(r"\\{unc}")),
            None => PathBuf::from(rest),
        };
    }
    for name in tail.into_iter().rev() {
        resolved.push(name);
    }
    resolved
}

fn require_home(home: Option<&str>, ctx: &Ctx) -> Option<PathBuf> {
    let h = home.filter(|h| !h.is_empty())?;
    Some(resolve_lenient(&absolute(h, &ctx.cwd), &ctx.cwd))
}

fn show(p: &Path) -> PyJson {
    string(&p.to_string_lossy())
}

pub fn restore_check(home: Option<&str>, rest: &[String], ctx: &Ctx) -> Option<Answer> {
    let parsed = parse(rest, &[value("--backup-path")], 0)?;
    let backup_path = parsed.value("--backup-path").filter(|p| !p.is_empty())?;
    let home = require_home(home, ctx)?;
    let backup = resolve_lenient(Path::new(backup_path), &ctx.cwd);
    let sqlite_backup = backup.join("studio.db");
    let manifest = backup.join("backup-manifest.json");
    let doc = dict([
        ("model_name", string("dream_studio_runtime_restore_check")),
        ("backup_path", show(&backup)),
        ("target_home", show(&home)),
        ("backup_exists", PyJson::Bool(backup.exists())),
        ("sqlite_backup_exists", PyJson::Bool(sqlite_backup.exists())),
        ("manifest_exists", PyJson::Bool(manifest.exists())),
        (
            "restore_ready",
            PyJson::Bool(backup.exists() && sqlite_backup.exists()),
        ),
        ("restore_executed", PyJson::Bool(false)),
        ("destructive", PyJson::Bool(false)),
        ("requires_operator_approval", PyJson::Bool(true)),
    ]);
    Answer::out(printed(&dumps(&doc, Some(2), true)))
}

pub fn backup(home: Option<&str>, rest: &[String], ctx: &Ctx) -> Option<Answer> {
    let parsed = parse(rest, &[value("--backup-dir"), flag("--execute")], 0)?;
    if parsed.flag("--execute") {
        return None; // the manifest names the shipped migration count
    }
    let home = require_home(home, ctx)?;
    let target_dir = match parsed.value("--backup-dir") {
        Some(d) if !d.is_empty() => resolve_lenient(Path::new(d), &ctx.cwd),
        _ => resolve_lenient(&home.join("backups"), &ctx.cwd),
    };
    let slug = ctx.slug();
    let backup_id = format!("backup-{slug}");
    let sqlite_exists = home.join("state").join("studio.db").exists();
    let doc = dict([
        ("model_name", string("dream_studio_runtime_backup")),
        ("status", string("planned")),
        ("backup_id", string(&backup_id)),
        ("backup_path", show(&target_dir.join(&backup_id))),
        ("sqlite_exists", PyJson::Bool(sqlite_exists)),
        ("execute", PyJson::Bool(false)),
        ("destructive", PyJson::Bool(false)),
        ("runtime_state_write", PyJson::Bool(false)),
        ("live_state_mutation", PyJson::Bool(false)),
        (
            "requires_operator_approval_for_live_home",
            PyJson::Bool(false),
        ),
    ]);
    Answer::out(printed(&dumps(&doc, Some(2), true)))
}
