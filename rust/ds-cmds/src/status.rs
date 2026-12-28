//! `ds status`: `core.installed_runtime.installed_runtime_model`, printed sorted.
//!
//! The document names the source root and the home, both as `Path.resolve()` writes them.
//! The source root is `--source-root`, else `DREAM_STUDIO_SOURCE_ROOT`, else the directory the
//! Python packages were installed into, which only Python can see; so this answers only when
//! the environment names the source root (and declines `--source-root`, which the router never
//! forwards). `status` is an authority command: in a home that lost its authority Python
//! refuses with the way back, so this answers only over an authority with a schema.

use std::path::{Path, PathBuf};

use ds_authority::pyjson::PyJson;

use crate::args::parse;
use crate::pyout::{dict, dumps, printed, string};
use crate::{has_authority_schema, locate, Answer, Ctx};

/// `Path.resolve()` of a path that exists: absolute, links followed, no `\\?\` prefix. A path
/// that does not exist is not resolved here (Python resolves its existing part and keeps the
/// rest as written, which this does not reproduce).
fn resolve(p: &Path) -> Option<PathBuf> {
    let canonical = std::fs::canonicalize(p).ok()?;
    let text = canonical.to_string_lossy();
    Some(match text.strip_prefix(r"\\?\") {
        Some(rest) => match rest.strip_prefix(r"UNC\") {
            Some(unc) => PathBuf::from(format!(r"\\{unc}")),
            None => PathBuf::from(rest),
        },
        None => canonical,
    })
}

pub fn status(home: Option<&str>, rest: &[String], ctx: &Ctx) -> Option<Answer> {
    parse(rest, &[], 0)?;
    let at = locate(home, ctx)?;
    if !has_authority_schema(&at.authority) {
        return None; // Python's lost-authority guard decides
    }
    let source = ctx.set("DREAM_STUDIO_SOURCE_ROOT")?;
    if source.starts_with('~') {
        return None;
    }
    let source = resolve(&crate::absolute(&source, &ctx.cwd))?;
    let home = resolve(&at.home)?;
    let sqlite = home.join("state").join("studio.db");
    let surface = [
        "ds status",
        "ds validate",
        "ds doctor",
        "ds backup",
        "ds restore-check",
        "ds restore",
    ];
    let doc = dict([
        ("model_name", string("dream_studio_installed_runtime_model")),
        ("derived_view", PyJson::Bool(true)),
        ("primary_authority", PyJson::Bool(false)),
        ("source_build_location", string(&source.to_string_lossy())),
        ("user_local_state_location", string(&home.to_string_lossy())),
        ("canonical_sqlite_path", string(&sqlite.to_string_lossy())),
        (
            "global_command_surface",
            PyJson::List(surface.iter().map(|s| string(s)).collect()),
        ),
        ("backup", string("ds backup")),
        ("restore_check", string("ds restore-check")),
        ("restore", string("ds restore <backup> --execute")),
        ("source_state_separation", PyJson::Bool(true)),
        ("live_db_write_authorized", PyJson::Bool(false)),
    ]);
    Answer::out(printed(&dumps(&doc, Some(2), true)))
}
