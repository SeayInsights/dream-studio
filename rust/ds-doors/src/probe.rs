//! `core.work_orders.artifact_envelope.wo_commits_after`, asked the way the close gates ask it:
//! `wo_commits_after(sha, resolve_project_root(work_order_id, db), work_order_id, title)`.
//!
//! A verdict graded at `sha` is stale exactly when new commits that name the work order landed
//! after it. `None` means git could not answer (no checkout, no git, an unknown sha, a timeout);
//! the caller decides whether that counts as stale, and `provenance_staleness` treats it as
//! fresh, so a probe that returns `None` where Python found commits lets a stale verdict pass.
//!
//! One place that can happen is not ported: a work order bound to another checkout. Python
//! revalidates the binding against git history to choose the root; [`roots`] reports it as
//! `bound` and resolves no root, so [`GitProbe`] would answer `None` for a question Python
//! can answer. [`GitProbe::supported`] reports that case; a door that runs the gates must call
//! it first and refuse.

use std::path::{Path, PathBuf};
use std::time::Duration;

use ds_authority::close_review::CommitProbe;
use ds_authority::pytext;

use crate::{gitx, roots};

/// `subprocess.run(..., timeout=15)`.
const TIMEOUT: Duration = Duration::from_secs(15);

pub struct GitProbe<'a> {
    /// The authority the work order's project root is resolved from.
    pub db: &'a Path,
}

impl GitProbe<'_> {
    /// Whether this probe answers as Python does for `work_order_id`: `Err` names the work order
    /// whose root this port cannot resolve (one bound to a checkout).
    pub fn supported(&self, work_order_id: &str) -> Result<(), String> {
        if roots::resolve(self.db, work_order_id).bound {
            return Err(format!(
                "work order {work_order_id} is bound to a checkout; resolving its root means \
                 revalidating the binding against git history, which this port does not do"
            ));
        }
        Ok(())
    }
}

impl CommitProbe for GitProbe<'_> {
    fn wo_commits_after(
        &self,
        sha: &str,
        work_order_id: &str,
        title: Option<&str>,
    ) -> Option<Vec<String>> {
        let root = roots::resolve_project_root(self.db, work_order_id);
        commits_after(sha, root.as_deref(), work_order_id, title)
    }
}

/// `wo_commits_after(sha, project_root, work_order_id, title)`.
pub fn commits_after(
    sha: &str,
    project_root: Option<&Path>,
    work_order_id: &str,
    title: Option<&str>,
) -> Option<Vec<String>> {
    let root: PathBuf = project_root?.to_path_buf();
    let mut patterns: Vec<String> = vec![
        work_order_id.to_string(),
        work_order_id.chars().take(8).collect(),
        format!("Work-Order: {work_order_id}"),
    ];
    if let Some(title) = title.filter(|t| !t.is_empty()) {
        let token = pytext::strip(title.split(" - ").next().unwrap_or("")).to_string();
        if !token.is_empty() && !patterns.contains(&token) {
            patterns.push(token);
        }
    }
    let range = format!("{sha}..HEAD");
    let mut found: Vec<String> = Vec::new();
    for pattern in &patterns {
        let grep = format!("--grep={pattern}");
        let out = gitx::run(
            Some(&root),
            &["log", &range, "--fixed-strings", &grep, "--format=%H"],
            TIMEOUT,
        )
        .ok()?;
        // Unknown sha / not a repo: staleness cannot be determined.
        if out.code != 0 {
            return None;
        }
        found.extend(
            pytext::splitlines(pytext::strip(&out.stdout))
                .into_iter()
                .filter(|h| !h.is_empty())
                .map(str::to_string),
        );
    }
    // Preserve order, drop duplicates across patterns.
    let mut seen = std::collections::HashSet::new();
    found.retain(|h| seen.insert(h.clone()));
    Some(found)
}
