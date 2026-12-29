//! `ds repair` and `ds update [--dry-run]`: `interfaces/cli/commands/system_health.py`, over
//! `ds-install` (`runtime.rs`).
//!
//! `repair` runs Python's whole doctor against the source root of the code it runs from and
//! keeps one fact, so it answers only when the environment does not name another source root
//! (a named root would be the one that doctor audits). `update` compares `VERSION` of the source
//! root with the installed-version marker, and, like `status`, answers only when
//! `DREAM_STUDIO_SOURCE_ROOT` names the source root (otherwise it is the directory the Python
//! packages sit in, which only Python can see). Both need a home Rust can name: `--home`, else
//! `DREAM_STUDIO_HOME`.

use ds_install::dumps_sorted;
use ds_install::pypath::resolve;
use ds_install::runtime::{repair_plan, update as update_report};

use crate::args::{flag, parse};
use crate::pyout::printed;
use crate::{absolute, locate, Answer, Ctx};

pub fn repair(home: Option<&str>, rest: &[String], ctx: &Ctx) -> Option<Answer> {
    parse(rest, &[], 0)?;
    if ctx.set("DREAM_STUDIO_SOURCE_ROOT").is_some() {
        return None;
    }
    let at = locate(home, ctx)?;
    let doc = repair_plan(&at.home, &ctx.cwd).ok()?;
    Answer::out(printed(&dumps_sorted(&doc)))
}

pub fn update(home: Option<&str>, rest: &[String], ctx: &Ctx) -> Option<Answer> {
    let parsed = parse(rest, &[flag("--dry-run")], 0)?;
    let at = locate(home, ctx)?;
    let source = ctx.set("DREAM_STUDIO_SOURCE_ROOT")?;
    if source.starts_with('~') {
        return None;
    }
    let source = resolve(&absolute(&source, &ctx.cwd), &ctx.cwd)?;
    let done = update_report(&source, &at.home, parsed.flag("--dry-run"), &ctx.cwd).ok()?;
    Answer::with_code(printed(&dumps_sorted(&done.doc)), done.code)
}
