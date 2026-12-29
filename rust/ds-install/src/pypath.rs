//! `pathlib.Path(text).resolve()` for the locations a runtime command names.
//!
//! Python's answer is absolute, follows symlinks for the part of the path that exists and keeps
//! the rest as typed, and (on Windows) has no `\\?\` prefix. The port reproduces that for the
//! spellings it is sure of and returns `None` for the rest, so a command can decline to Python
//! instead of printing a path Python would have written differently:
//!
//! * a `..` that follows a link: Python collapses `..` before it resolves links on Windows and
//!   after on POSIX, so the two disagree there; a `..` after a plain directory (or after a path
//!   that does not exist) is collapsed, which both do the same;
//! * a name that is not UTF-8 or holds a NUL;
//! * on Windows a UNC, verbatim or device path, a drive-relative `C:name` and a rooted path with
//!   no drive.

use std::path::{Component, Path, PathBuf};

/// The text of `path` when it is a spelling this module resolves exactly.
fn plain(path: &Path) -> Option<&str> {
    let text = path.to_str()?;
    if text.contains('\0') || text.is_empty() {
        return None;
    }
    if cfg!(windows) {
        let bytes = text.as_bytes();
        if text.starts_with("\\\\") || text.starts_with("//") {
            return None;
        }
        if bytes.len() >= 2 && bytes[1] == b':' {
            // `C:name` is relative to the drive's own working directory; only `C:\name` is exact.
            if bytes.len() < 3 || !matches!(bytes[2], b'\\' | b'/') {
                return None;
            }
        } else if text.starts_with('\\') || text.starts_with('/') {
            return None;
        }
    }
    Some(text)
}

/// `\\?\C:\x` as `C:\x` and `\\?\UNC\h\s\x` as `\\h\s\x`: what `os.path.realpath` returns.
///
/// A deliberate twin of `ds_golden::without_verbatim_prefix` (`rust/ds-golden/src/lib.rs`). `ds-golden`
/// is a dev-dependency of this crate, so shipping code cannot call it, and a shared crate for one
/// ten-line function would add a dependency edge. Change one, change both.
fn without_verbatim(path: PathBuf) -> PathBuf {
    let text = path.to_string_lossy();
    if let Some(rest) = text.strip_prefix(r"\\?\UNC\") {
        return PathBuf::from(format!(r"\\{rest}"));
    }
    if let Some(rest) = text.strip_prefix(r"\\?\") {
        return PathBuf::from(rest);
    }
    path
}

/// `Path(path).resolve()` with `cwd` as the working directory, or `None` for a spelling this port
/// does not resolve identically (see the module docs).
pub fn resolve(path: &Path, cwd: &Path) -> Option<PathBuf> {
    plain(path)?;
    let absolute = if path.is_absolute() {
        path.to_path_buf()
    } else {
        cwd.join(path)
    };
    // `components()` drops `.` and repeated separators, as pathlib's parsing does; a `..` removes
    // the component before it, which is only the same as following the path when that is not a link.
    let mut normalized = PathBuf::new();
    for component in absolute.components() {
        match component {
            Component::ParentDir => {
                let is_link = std::fs::symlink_metadata(&normalized)
                    .map(|m| m.file_type().is_symlink())
                    .unwrap_or(false);
                if is_link {
                    return None;
                }
                normalized.pop();
            }
            other => normalized.push(other.as_os_str()),
        }
    }
    let mut head = normalized.clone();
    let mut tail: Vec<std::ffi::OsString> = Vec::new();
    let base = loop {
        match std::fs::canonicalize(&head) {
            Ok(found) => break without_verbatim(found),
            Err(_) => {
                let name = head.file_name()?.to_os_string();
                tail.push(name);
                if !head.pop() {
                    return None;
                }
            }
        }
    };
    let mut out = base;
    for name in tail.into_iter().rev() {
        out.push(name);
    }
    Some(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_existing_directory_is_canonical_and_the_missing_tail_is_kept_as_typed() {
        let dir = tempfile::tempdir().unwrap();
        let root = resolve(dir.path(), Path::new("/")).unwrap();
        let tail = resolve(&dir.path().join("No").join("Such"), Path::new("/")).unwrap();
        assert_eq!(tail, root.join("No").join("Such"));
        assert!(!tail.to_string_lossy().starts_with(r"\\?\"));
    }

    #[test]
    fn another_spelling_of_an_existing_path_resolves_to_the_real_one() {
        let dir = tempfile::tempdir().unwrap();
        let real = resolve(dir.path(), Path::new("/")).unwrap();
        let sub = real.join("sub");
        std::fs::create_dir(&sub).unwrap();
        let alias = if cfg!(windows) {
            // The file system is case-insensitive and reports the real case.
            PathBuf::from(sub.to_string_lossy().to_uppercase())
        } else {
            #[cfg(unix)]
            std::os::unix::fs::symlink(&sub, real.join("link")).unwrap();
            real.join("link")
        };
        assert_eq!(resolve(&alias, Path::new("/")).unwrap(), sub);
        // ... and the missing tail is kept as typed after it.
        assert_eq!(
            resolve(&alias.join("Not").join("There"), Path::new("/")).unwrap(),
            sub.join("Not").join("There")
        );
    }

    #[test]
    fn a_relative_path_is_taken_from_the_working_directory() {
        let dir = tempfile::tempdir().unwrap();
        let root = resolve(dir.path(), Path::new("/")).unwrap();
        assert_eq!(
            resolve(Path::new("./a/./b"), dir.path()).unwrap(),
            root.join("a").join("b")
        );
    }

    #[test]
    fn a_parent_component_is_collapsed_unless_it_follows_a_link() {
        let dir = tempfile::tempdir().unwrap();
        let real = resolve(dir.path(), Path::new("/")).unwrap();
        assert_eq!(
            resolve(Path::new("a/../b"), dir.path()).unwrap(),
            real.join("b")
        );
        assert_eq!(
            resolve(Path::new("../x"), &real.join("sub")).unwrap(),
            real.join("x")
        );
        #[cfg(unix)]
        {
            std::fs::create_dir(real.join("target")).unwrap();
            std::os::unix::fs::symlink(real.join("target"), real.join("link")).unwrap();
            assert_eq!(resolve(Path::new("link/../b"), &real), None);
        }
    }

    #[test]
    fn nothing_is_not_a_path() {
        assert_eq!(resolve(Path::new(""), Path::new("/")), None);
    }

    #[cfg(windows)]
    #[test]
    fn windows_spellings_python_resolves_differently_are_declined() {
        let cwd = Path::new(r"C:\w");
        for text in [r"\\server\share\x", r"\\?\C:\x", "C:x", r"\x", "//h/s"] {
            assert_eq!(resolve(Path::new(text), cwd), None, "{text}");
        }
        assert!(resolve(Path::new(r"C:\x\y"), cwd).is_some());
        assert!(resolve(Path::new("C:/x/y"), cwd).is_some());
    }
}
