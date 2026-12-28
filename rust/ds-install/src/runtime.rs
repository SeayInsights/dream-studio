//! `ds update` and `ds repair`: `interfaces/cli/commands/system_health.py` (`_update_command`,
//! `_repair_plan`) over the installed-version marker (`core/config/paths.installed_version`).
//!
//! Both answer from files of the home alone:
//!
//! * `repair` is a plan: Python runs the whole doctor first and reads one fact from it, whether
//!   `<home>/state/studio.db` exists, so that is all the port reads. It writes nothing.
//! * `update` compares `<source root>/VERSION` with the marker `<home>/state/installed-version`
//!   and reports. Stamping the marker is declined: Python writes it only when the code it runs
//!   from is a source checkout (`is_source_checkout()`, a fact about where the Python packages
//!   sit), which this port cannot see.
//!
//! Python reads both files as UTF-8 text and splits and strips on `str.isspace`. Rust's notion of
//! white space differs by `U+001C..U+001F`, which Python counts, so a file holding one of those is
//! declined, as is one that is not UTF-8 (Python raises).

use std::fs;
use std::path::Path;

use serde_json::{json, Value};

use crate::backup::{runtime_paths, Declined};

/// Python's `str.isspace` and Rust's `char::is_whitespace` agree except on these.
fn only_shared_whitespace(text: &str) -> bool {
    !text.chars().any(|c| ('\u{1c}'..='\u{1f}').contains(&c))
}

/// `Path.read_text(encoding="utf-8")` of a regular file: `Ok(None)` when it is not a file.
pub(crate) fn read_text(path: &Path) -> Result<Option<String>, Declined> {
    if !path.is_file() {
        return Ok(None);
    }
    let text =
        fs::read_to_string(path).map_err(|e| Declined(format!("{}: {e}", path.display())))?;
    // `read_text` is a text-mode read: `\r\n` and a lone `\r` become `\n`.
    let text = text.replace("\r\n", "\n").replace('\r', "\n");
    if only_shared_whitespace(&text) {
        Ok(Some(text))
    } else {
        Err(Declined(format!(
            "{} holds a control separator",
            path.display()
        )))
    }
}

/// `installed_version(home)`: `(version, sha)` from `<home>/state/installed-version`.
pub fn installed_version(home: &Path) -> Result<(Option<String>, Option<String>), Declined> {
    let marker = home.join("state").join("installed-version");
    let Some(text) = read_text(&marker)? else {
        return Ok((None, None));
    };
    let mut parts = text.split_whitespace();
    let version = parts.next().map(str::to_string);
    let sha = parts.next().map(str::to_string);
    Ok((version, sha))
}

/// `ds repair`: the plan document (always exit 0).
pub fn repair_plan(home: &Path, cwd: &Path) -> Result<Value, Declined> {
    let paths = runtime_paths(home, cwd)?;
    let mut actions: Vec<&str> = vec![];
    if !paths.sqlite_path().exists() {
        actions.push("Run ds migrate init to create the authority.");
    }
    Ok(json!({
        "model_name": "dream_studio_repair_plan",
        "derived_view": true,
        "primary_authority": false,
        "repair_executed": false,
        "mutation_authorized": false,
        "delete_authorized": false,
        "actions": actions,
        "status": if actions.is_empty() { "pass" } else { "attention_required" },
        "rollback_guidance": "No rollback required; this command is plan-only.",
    }))
}

/// What `ds update` answered: the document and its exit code.
pub struct Updated {
    pub doc: Value,
    pub code: u8,
}

/// `ds update [--dry-run]` with `source_root` already resolved.
pub fn update(
    source_root: &Path,
    home: &Path,
    dry_run: bool,
    cwd: &Path,
) -> Result<Updated, Declined> {
    let paths = runtime_paths(home, cwd)?;
    let repo_version = read_text(&source_root.join("VERSION"))?.map(|t| t.trim().to_string());
    let Some(repo_version) = repo_version else {
        return Ok(Updated {
            doc: json!({"ok": false, "error": "VERSION file not found in source root"}),
            code: 1,
        });
    };
    let installed = installed_version(&paths.home)?.0;
    if installed.as_deref() == Some(repo_version.as_str()) {
        return Ok(Updated {
            doc: json!({"ok": true, "status": "already_current", "version": repo_version}),
            code: 0,
        });
    }
    if dry_run {
        return Ok(Updated {
            doc: json!({
                "ok": true,
                "status": "update_available",
                "from": installed,
                "to": repo_version,
                "dry_run": true,
                "would_run": "write the installed-version marker",
            }),
            code: 0,
        });
    }
    Err(Declined(
        "stamping the marker depends on is_source_checkout() of the Python code root".into(),
    ))
}
