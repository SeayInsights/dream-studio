//! `ds backup`, `ds restore-check` and `ds restore`: `interfaces/cli/commands/system_lifecycle.py`
//! over `core/installed_productization_backup.py`. The work is `ds-install`; this module is the
//! argparse contract (`--home` before the command, the options of each, nothing else) and the
//! printing.
//!
//! All three need `--home` (Python refuses without it: `_require_home_for_install`). What
//! `ds-install` declines (a path spelling Python resolves differently, an authority or sidecar
//! that is not a file, a restore over itself) is declined here before anything is written, and
//! Python answers.

use std::path::Path;

use ds_install::{
    backup_runtime, dumps_sorted, restore_runtime, restore_runtime_check, Clock, Unanswered,
};
use serde_json::Value;

use crate::args::{flag, parse, value};
use crate::pyout::printed;
use crate::{Answer, Ctx};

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
