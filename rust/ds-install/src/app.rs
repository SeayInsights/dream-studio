//! The activation step of `ds self-install` (`core/self_install.py`): make an installed app the
//! live one, and remember the one it replaced.
//!
//! Layout under the home (`H`): `H/app/<id>/` is one app, `H/app/current` is a link to the live
//! one (a directory junction on Windows, which needs no privilege, a symlink elsewhere),
//! `H/app/previous` is a text file naming the app `current` replaced (what a rollback returns to),
//! and `H/state/installed-version` holds `<version> <sha>`. [`activate`] is Python's `_activate`
//! without the launcher, whose text names the Python environment a Rust app does not have.
//!
//! The order is Python's, and is what makes it safe: the new link is built beside `current` first
//! and swapped in whole; on Windows, where a junction cannot be renamed over another, the old one
//! goes first and is put back if the rename fails.

use std::fs;
use std::io;
use std::path::{Path, PathBuf};

use crate::backup::Failed;

pub const APP_DIRNAME: &str = "app";
pub const CURRENT: &str = "current";
pub const PREVIOUS: &str = "previous";

fn failed(path: &Path, e: impl std::fmt::Display) -> Failed {
    Failed(format!("{}: {e}", path.display()))
}

/// `Path.write_text`: a text-mode write, `\n` is the platform's line end.
fn write_text(path: &Path, text: &str) -> io::Result<()> {
    if cfg!(windows) {
        fs::write(path, text.replace('\n', "\r\n"))
    } else {
        fs::write(path, text)
    }
}

/// Is `path` a link (symlink, or on Windows a junction), without following it?
pub fn is_link(path: &Path) -> bool {
    fs::symlink_metadata(path).is_ok_and(|m| m.file_type().is_symlink())
}

/// The target of a link as `os.readlink` gives it (without a Windows `\??\` prefix).
fn read_link(path: &Path) -> io::Result<PathBuf> {
    let target = fs::read_link(path)?;
    let text = target.to_string_lossy();
    Ok(match text.strip_prefix(r"\??\") {
        Some(rest) => PathBuf::from(rest),
        None => target,
    })
}

/// `_read_link`: the app id `current` points at, or `None` when it is not a link.
pub fn read_current(app_root: &Path) -> Option<String> {
    let link = app_root.join(CURRENT);
    if !is_link(&link) {
        return None;
    }
    let target = read_link(&link).ok()?;
    target.file_name().map(|n| n.to_string_lossy().into_owned())
}

/// `_make_link`: a directory junction on Windows, a symlink elsewhere. A junction needs its
/// target to exist (`_winapi.CreateJunction` raises `FileNotFoundError` without one); a symlink
/// does not.
pub fn make_link(link: &Path, target: &Path) -> Result<(), Failed> {
    #[cfg(windows)]
    {
        if !target.exists() {
            return Err(failed(target, "a junction needs an existing target"));
        }
        // `mklink` reads `/` as a switch: every separator must be a backslash.
        let spelled = |p: &Path| p.to_string_lossy().replace('/', "\\");
        let out = std::process::Command::new("cmd")
            .arg("/C")
            .arg("mklink")
            .arg("/J")
            .arg(spelled(link))
            .arg(spelled(target))
            .output()
            .map_err(|e| failed(link, e))?;
        if out.status.success() {
            Ok(())
        } else {
            let said = String::from_utf8_lossy(&out.stderr).into_owned()
                + &String::from_utf8_lossy(&out.stdout);
            Err(failed(link, said.trim()))
        }
    }
    #[cfg(not(windows))]
    {
        std::os::unix::fs::symlink(target, link).map_err(|e| failed(link, e))
    }
}

/// `_remove_link`: remove the link itself, never what it points at; refuse a real directory or
/// file.
fn remove_link(link: &Path) -> Result<(), Failed> {
    if is_link(link) {
        #[cfg(windows)]
        let removed = fs::remove_dir(link);
        #[cfg(not(windows))]
        let removed = fs::remove_file(link);
        removed.map_err(|e| failed(link, e))
    } else if link.exists() {
        Err(Failed(format!(
            "{} exists and is not a link; refusing to replace it",
            link.display()
        )))
    } else {
        Ok(())
    }
}

/// `switch_current(app_root, app_id)`: point `app/current` at `app/<app_id>`.
pub fn switch_current(app_root: &Path, app_id: &str) -> Result<(), Failed> {
    let target = app_root.join(app_id);
    let current = app_root.join(CURRENT);
    let staged = app_root.join(format!("{CURRENT}.new"));
    if is_link(&staged) {
        remove_link(&staged)?;
    }
    make_link(&staged, &target)?;
    if !cfg!(windows) {
        return fs::rename(&staged, &current).map_err(|e| failed(&current, e));
    }
    // A junction cannot be renamed over another, so the old one goes first; if the rename
    // then fails, the old link is put back rather than leaving no `current` at all.
    let old_target = if is_link(&current) {
        read_link(&current).ok()
    } else {
        None
    };
    if old_target.is_some() || current.exists() {
        remove_link(&current)?;
    }
    if let Err(e) = fs::rename(&staged, &current) {
        if let Some(old) = old_target {
            let _ = make_link(&current, &old);
        }
        return Err(failed(&current, e));
    }
    Ok(())
}

/// `_activate` without the launcher: record `current` as `previous` when it is another app,
/// switch `current` to `app_id`, and write `state/installed-version` as `<version> <sha>`.
pub fn activate(
    home: &Path,
    app_id: &str,
    version: &str,
    sha: &str,
    current: Option<&str>,
) -> Result<(), Failed> {
    let app_root = home.join(APP_DIRNAME);
    if let Some(before) = current {
        if !before.is_empty() && before != app_id {
            let previous = app_root.join(PREVIOUS);
            write_text(&previous, &format!("{before}\n")).map_err(|e| failed(&previous, e))?;
        }
    }
    switch_current(&app_root, app_id)?;
    let state = home.join("state");
    fs::create_dir_all(&state).map_err(|e| failed(&state, e))?;
    let marker = state.join("installed-version");
    write_text(&marker, &format!("{version} {sha}\n")).map_err(|e| failed(&marker, e))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_link_to_a_missing_target_is_python_s_on_each_platform() {
        let dir = tempfile::tempdir().unwrap();
        let made = make_link(&dir.path().join("l"), &dir.path().join("missing"));
        // `_winapi.CreateJunction` raises; `symlink_to` does not.
        assert_eq!(made.is_ok(), !cfg!(windows), "{made:?}");
    }

    #[test]
    fn current_is_none_until_it_is_a_link() {
        let dir = tempfile::tempdir().unwrap();
        assert_eq!(read_current(dir.path()), None);
        fs::create_dir(dir.path().join(CURRENT)).unwrap();
        assert_eq!(read_current(dir.path()), None);
    }
}
