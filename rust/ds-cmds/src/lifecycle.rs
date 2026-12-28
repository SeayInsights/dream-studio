//! `ds backup`, `ds restore-check` and `ds restore`: `interfaces/cli/commands/system_lifecycle.py`
//! over `core/installed_productization_backup.py`. The work is `ds-install`; this module is the
//! argparse contract (`--home` before the command, the options of each, nothing else) and the
//! printing.
//!
//! All three need `--home` (Python refuses without it: `_require_home_for_install`). What
//! `ds-install` declines (a path spelling Python resolves differently, an authority or sidecar
//! that is not a file, a restore over itself) is declined here before anything is written, and
//! Python answers.

use std::path::{Component, Path, PathBuf};

use ds_install::{
    backup_runtime, dumps_sorted, restore_runtime, restore_runtime_check, Clock, Unanswered,
};
use serde_json::Value;

use crate::args::{flag, parse, value};
use crate::pyout::printed;
use crate::{absolute, Answer, Ctx};

/// Kept for `files.rs`; the three commands of this module resolve through `ds_install::pypath`.
///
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

fn clock(ctx: &Ctx) -> Clock {
    let now = (ctx.now)();
    Clock {
        secs: now.secs,
        micros: now.micros,
    }
}

/// The document `ds-install` produced, printed as Python's `_print` does, or the decline (`None`)
/// or the exit 1 a Python traceback would have been.
fn answer(result: Result<Value, Unanswered>) -> Option<Answer> {
    match result {
        Ok(doc) => Answer::out(printed(&dumps_sorted(&doc))),
        Err(Unanswered::Declined(_)) => None,
        Err(Unanswered::Failed(_)) => Answer::with_code(String::new(), 1),
    }
}

fn require_home(home: Option<&str>) -> Option<&Path> {
    home.filter(|h| !h.is_empty()).map(Path::new)
}

pub fn restore_check(home: Option<&str>, rest: &[String], ctx: &Ctx) -> Option<Answer> {
    let parsed = parse(rest, &[value("--backup-path")], 0)?;
    let backup_path = parsed.value("--backup-path").filter(|p| !p.is_empty())?;
    let home = require_home(home)?;
    answer(restore_runtime_check(home, Path::new(backup_path), &ctx.cwd).map_err(Unanswered::from))
}

pub fn backup(home: Option<&str>, rest: &[String], ctx: &Ctx) -> Option<Answer> {
    let parsed = parse(rest, &[value("--backup-dir"), flag("--execute")], 0)?;
    let home = require_home(home)?;
    answer(backup_runtime(
        home,
        parsed.value("--backup-dir"),
        parsed.flag("--execute"),
        &ctx.cwd,
        clock(ctx),
    ))
}

pub fn restore(home: Option<&str>, rest: &[String], ctx: &Ctx) -> Option<Answer> {
    let parsed = parse(
        rest,
        &[flag("--execute"), flag("--force"), value("--backup-dir")],
        1,
    )?;
    let home = require_home(home)?;
    answer(restore_runtime(
        home,
        Path::new(&parsed.positionals[0]),
        parsed.value("--backup-dir"),
        parsed.flag("--execute"),
        parsed.flag("--force"),
        &ctx.cwd,
        clock(ctx),
    ))
}
