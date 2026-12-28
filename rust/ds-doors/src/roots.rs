//! `core/work_orders/project_roots.py`: which directory a work order's work is in.
//!
//! Ported for a work order that is NOT bound to a checkout. A bound one (a `checkout_bound`
//! column, a bound delivery boundary or a checkout marker) is reported as `bound` and the
//! doors refuse it: resolving it means revalidating the checkout against git history, which
//! this port does not do.

use std::path::{Path, PathBuf};

use rusqlite::{Connection, OpenFlags, OptionalExtension};

use crate::gitx;

const MAX_DISCOVERY_DEPTH: usize = 2;
const SKIP_DIRS: &[&str] = &[
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    "dist",
    "build",
    ".idea",
    ".vscode",
];

#[derive(Default, Debug)]
pub struct Roots {
    pub declared: Option<PathBuf>,
    pub roots: Vec<PathBuf>,
    pub is_container: bool,
    pub versioned: bool,
    pub reason: Option<String>,
    /// The work order is bound to a checkout: this port does not resolve those.
    pub bound: bool,
}

impl Roots {
    /// `ProjectRoots.primary`: one root is itself; many roots resolve to the declared
    /// container; none is `None`.
    pub fn primary(&self) -> Option<PathBuf> {
        if self.roots.len() == 1 {
            return Some(self.roots[0].clone());
        }
        if !self.roots.is_empty() {
            return self.declared.clone();
        }
        None
    }
}

/// `str(Path(x))`: Python normalises separators on Windows.
pub fn py_path_str(p: &Path) -> String {
    let s = p.to_string_lossy().into_owned();
    if cfg!(windows) {
        let s = s.replace('/', "\\");
        let trimmed = s.trim_end_matches('\\');
        if trimmed.len() == 2 && trimmed.ends_with(':') {
            return format!("{trimmed}\\");
        }
        return if trimmed.is_empty() {
            s
        } else {
            trimmed.to_string()
        };
    }
    s
}

fn git_kind(path: &Path) -> Option<&'static str> {
    let marker = path.join(".git");
    if marker.is_dir() {
        Some("repository")
    } else if marker.is_file() {
        Some("worktree")
    } else {
        None
    }
}

fn discover(root: &Path) -> Vec<PathBuf> {
    let mut repos = Vec::new();
    let mut frontier = std::collections::VecDeque::from([(root.to_path_buf(), 0usize)]);
    while let Some((current, level)) = frontier.pop_front() {
        if level >= MAX_DISCOVERY_DEPTH {
            continue;
        }
        let Ok(entries) = std::fs::read_dir(&current) else {
            continue;
        };
        let mut children: Vec<PathBuf> = entries
            .filter_map(|e| e.ok().map(|e| e.path()))
            .filter(|p| p.is_dir())
            .collect();
        children.sort();
        for child in children {
            let name = child.file_name().and_then(|n| n.to_str()).unwrap_or("");
            if SKIP_DIRS.contains(&name) {
                continue;
            }
            match git_kind(&child) {
                Some("repository") => repos.push(child),
                Some(_) => {}
                None => frontier.push_back((child, level + 1)),
            }
        }
    }
    repos
}

/// `resolve_project_roots` for a work order that is not bound to a checkout.
pub fn resolve(db: &Path, work_order_id: &str) -> Roots {
    let conn = match Connection::open_with_flags(
        db,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_URI,
    ) {
        Ok(c) => c,
        Err(e) => {
            return Roots {
                reason: Some(format!("authority unavailable: {e}")),
                ..Roots::default()
            }
        }
    };
    let query = |sql: &str| -> rusqlite::Result<Option<(Option<String>, Option<i64>)>> {
        conn.query_row(sql, [work_order_id], |r| Ok((r.get(0)?, r.get(1)?)))
            .optional()
    };
    let mut row = query(
        "SELECT p.project_path, w.checkout_bound FROM business_work_orders w \
         LEFT JOIN business_projects p ON w.project_id = p.project_id \
         WHERE w.work_order_id = ?",
    );
    // A released database may predate the `checkout_bound` column (schema 161).
    if let Err(e) = &row {
        if e.to_string()
            .to_lowercase()
            .contains("no such column: w.checkout_bound")
        {
            row = query(
                "SELECT p.project_path, NULL FROM business_work_orders w \
                 LEFT JOIN business_projects p ON w.project_id = p.project_id \
                 WHERE w.work_order_id = ?",
            );
        }
    }
    let (path, bound_col) = match row {
        Ok(Some(r)) => r,
        Ok(None) => {
            return Roots {
                reason: Some("authority query failed: work order not found".into()),
                ..Roots::default()
            }
        }
        Err(e) => {
            return Roots {
                reason: Some(format!("authority query failed: {e}")),
                ..Roots::default()
            }
        }
    };
    if bound_col.unwrap_or(0) != 0 || has_binding_evidence(&conn, work_order_id) {
        return Roots {
            declared: path.filter(|p| !p.is_empty()).map(PathBuf::from),
            bound: true,
            ..Roots::default()
        };
    }
    let Some(declared) = path.filter(|p| !p.is_empty()).map(PathBuf::from) else {
        return Roots {
            reason: Some("the project declares no project_path".into()),
            ..Roots::default()
        };
    };
    if !declared.is_dir() {
        return Roots {
            reason: Some(format!(
                "declared project_path is not a directory: {}",
                py_path_str(&declared)
            )),
            declared: Some(declared),
            ..Roots::default()
        };
    }
    if git_kind(&declared).is_some() {
        return Roots {
            roots: vec![declared.clone()],
            declared: Some(declared),
            versioned: true,
            ..Roots::default()
        };
    }
    let repos = discover(&declared);
    if !repos.is_empty() {
        return Roots {
            roots: repos,
            declared: Some(declared),
            is_container: true,
            versioned: true,
            ..Roots::default()
        };
    }
    Roots {
        roots: vec![declared.clone()],
        declared: Some(declared),
        versioned: false,
        ..Roots::default()
    }
}

/// A checkout marker, or a delivery boundary that says it is bound.
fn has_binding_evidence(conn: &Connection, work_order_id: &str) -> bool {
    let marker = conn
        .query_row(
            "SELECT 1 FROM business_work_order_artifacts WHERE work_order_id = ? \
             AND kind = 'report' AND instance_key = 'checkout_binding_marker'",
            [work_order_id],
            |_| Ok(()),
        )
        .optional();
    if matches!(marker, Ok(Some(()))) {
        return true;
    }
    crate::boundary::read(conn, work_order_id)
        .and_then(|b| b.get("checkout_bound").cloned())
        .map(|v| crate::boundary::truthy(&v))
        .unwrap_or(false)
}

/// `core.work_orders.verify_executor.resolve_project_root`.
pub fn resolve_project_root(db: &Path, work_order_id: &str) -> Option<PathBuf> {
    resolve(db, work_order_id).primary()
}

/// `_git_location`: the directory git names for `argument`, `None` when it names none.
fn git_location(path: &Path, argument: &str) -> Result<Option<PathBuf>, String> {
    match gitx::run(Some(path), &["rev-parse", argument], gitx::TIMEOUT) {
        Err(e) => Err(format!(
            "cannot inspect checkout at {}: {e:?}",
            py_path_str(path)
        )),
        Ok(out) if out.code != 0 || out.stdout.trim().is_empty() => Ok(None),
        Ok(out) => Ok(Some(resolve_path(&path.join(out.stdout.trim())))),
    }
}

/// `Path.resolve()`: absolute, symlinks followed, no `\\?\` prefix.
pub fn resolve_path(p: &Path) -> PathBuf {
    let abs = std::fs::canonicalize(p).unwrap_or_else(|_| {
        if p.is_absolute() {
            p.to_path_buf()
        } else {
            std::env::current_dir().unwrap_or_default().join(p)
        }
    });
    let s = abs.to_string_lossy();
    match s.strip_prefix(r"\\?\") {
        Some(rest) if !rest.starts_with("UNC") => PathBuf::from(rest),
        _ => abs,
    }
}

/// `validate_checkout`: the checkout root when `checkout` shares the declared repository.
/// `Err(Ok(msg))` is Python's `ValueError`, `Err(Err(msg))` its `RuntimeError`.
pub fn validate_checkout(
    declared: &Path,
    checkout: &Path,
) -> Result<PathBuf, Result<String, String>> {
    let candidate = resolve_path(checkout);
    let expected = resolve_path(declared);
    if !candidate.is_dir() || !expected.is_dir() {
        return Err(Ok(
            "checkout or registered project path does not exist".into()
        ));
    }
    let top = git_location(&candidate, "--show-toplevel").map_err(Err)?;
    let expected_top = git_location(&expected, "--show-toplevel").map_err(Err)?;
    let common = git_location(&candidate, "--git-common-dir").map_err(Err)?;
    let expected_common = git_location(&expected, "--git-common-dir").map_err(Err)?;
    match (top, common) {
        (Some(top), Some(common))
            if expected_top.as_deref() == Some(expected.as_path())
                && Some(&common) == expected_common.as_ref() =>
        {
            Ok(top)
        }
        _ => Err(Ok(format!(
            "{} is not a checkout of the registered repository at {}",
            py_path_str(&candidate),
            py_path_str(&expected)
        ))),
    }
}
