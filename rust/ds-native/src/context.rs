//! A context packet: what a model needs to read about one function without reading the
//! repository. The function's own source, the definitions of what it calls, and the functions that
//! call it, each bounded.
//!
//! Calls are matched by name: the last segment of the callee against the last segment of a
//! function's qualified name. That is a guess where two functions share a name, so a callee lists
//! every definition it could be (up to a limit) rather than picking one, and a name defined nowhere
//! in the repository is listed with no definitions (a library or builtin).

use std::collections::BTreeMap;
use std::path::Path;

use serde_json::{json, Value};

use crate::repo_map::{repo_map, FnEntry};

#[derive(Clone, Copy, Debug)]
pub struct Limits {
    /// Lines of the function's own source kept.
    pub max_source_lines: usize,
    /// Callers listed.
    pub max_callers: usize,
    /// Distinct callee names listed.
    pub max_callees: usize,
    /// Definitions listed for one callee name.
    pub max_definitions: usize,
}

impl Default for Limits {
    fn default() -> Self {
        Limits {
            max_source_lines: 120,
            max_callers: 10,
            max_callees: 20,
            max_definitions: 3,
        }
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct Site {
    pub path: String,
    pub qualname: String,
    pub start_line: usize,
    pub end_line: usize,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Callee {
    pub name: String,
    /// Empty when the repository defines no function of that name.
    pub definitions: Vec<Site>,
    /// Definitions found beyond `max_definitions`.
    pub more_definitions: usize,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Packet {
    pub target: Site,
    pub source: String,
    /// Lines of the function left out of `source`.
    pub source_lines_omitted: usize,
    pub callees: Vec<Callee>,
    pub callees_omitted: usize,
    pub callers: Vec<Site>,
    pub callers_omitted: usize,
}

#[derive(Debug, thiserror::Error)]
pub enum ContextError {
    #[error("{0}")]
    Io(#[from] std::io::Error),
    #[error("{path}: {reason}")]
    Unreadable { path: String, reason: String },
    #[error("{path} defines no function {qualname}")]
    NoSuchFunction { path: String, qualname: String },
}

/// The name a call to this function is written with: `Class.method#2` is called `method`.
fn simple_name(qualname: &str) -> &str {
    let last = qualname.rsplit('.').next().unwrap_or(qualname);
    last.split(crate::ast::OCCURRENCE).next().unwrap_or(last)
}

/// The order a packet lists sites in: the target's own file first, then by path and line.
fn near(target_path: &str, a: &Site, b: &Site) -> std::cmp::Ordering {
    (a.path != target_path, &a.path, a.start_line).cmp(&(
        b.path != target_path,
        &b.path,
        b.start_line,
    ))
}

fn site(path: &str, f: &FnEntry) -> Site {
    Site {
        path: path.to_string(),
        qualname: f.qualname.clone(),
        start_line: f.start_line,
        end_line: f.end_line,
    }
}

/// The packet for function `qualname` of `path` (relative to `root`, with `/`).
pub fn context_packet(
    root: &Path,
    path: &str,
    qualname: &str,
    limits: Limits,
    cache: Option<&Path>,
) -> Result<Packet, ContextError> {
    let map = repo_map(root, cache)?;
    let file =
        map.files
            .iter()
            .find(|f| f.path == path)
            .ok_or_else(|| ContextError::Unreadable {
                path: path.to_string(),
                reason: "not a source file under the root".into(),
            })?;
    if let Some(error) = &file.error {
        return Err(ContextError::Unreadable {
            path: path.to_string(),
            reason: error.clone(),
        });
    }
    let target = file
        .functions
        .iter()
        .find(|f| f.qualname == qualname)
        .ok_or_else(|| ContextError::NoSuchFunction {
            path: path.to_string(),
            qualname: qualname.to_string(),
        })?;
    let target_site = site(&file.path, target);

    let text = std::fs::read(root.join(path))?;
    let text = String::from_utf8_lossy(&text)
        .replace("\r\n", "\n")
        .replace('\r', "\n");
    let lines: Vec<&str> = text
        .lines()
        .skip(target.start_line - 1)
        .take(target.end_line - target.start_line + 1)
        .collect();
    let kept = lines.len().min(limits.max_source_lines);
    let source = lines[..kept].join("\n");

    // Every definition in the repository by the name a call to it is written with.
    let mut by_name: BTreeMap<&str, Vec<Site>> = BTreeMap::new();
    for f in &map.files {
        for func in &f.functions {
            by_name
                .entry(simple_name(&func.qualname))
                .or_default()
                .push(site(&f.path, func));
        }
    }

    let mut callees: Vec<Callee> = target
        .calls
        .iter()
        .map(|name| {
            let mut defs = by_name.get(name.as_str()).cloned().unwrap_or_default();
            // The same file first, then the path.
            defs.sort_by(|a, b| near(&target_site.path, a, b));
            let more = defs.len().saturating_sub(limits.max_definitions);
            defs.truncate(limits.max_definitions);
            Callee {
                name: name.clone(),
                definitions: defs,
                more_definitions: more,
            }
        })
        .collect();
    // What the repository defines comes before what it does not: that is what is worth reading.
    callees.sort_by_key(|c| c.definitions.is_empty());
    let callees_omitted = callees.len().saturating_sub(limits.max_callees);
    callees.truncate(limits.max_callees);

    let me = simple_name(&target.qualname);
    let mut callers: Vec<Site> = map
        .files
        .iter()
        .flat_map(|f| f.functions.iter().map(move |func| (f, func)))
        .filter(|(f, func)| {
            func.calls.iter().any(|c| c == me)
                && !(f.path == target_site.path && func.qualname == target.qualname)
        })
        .map(|(f, func)| site(&f.path, func))
        .collect();
    callers.sort_by(|a, b| near(&target_site.path, a, b));
    let callers_omitted = callers.len().saturating_sub(limits.max_callers);
    callers.truncate(limits.max_callers);

    Ok(Packet {
        target: target_site,
        source,
        source_lines_omitted: lines.len() - kept,
        callees,
        callees_omitted,
        callers,
        callers_omitted,
    })
}

fn site_json(s: &Site) -> Value {
    json!({"path": s.path, "qualname": s.qualname, "start_line": s.start_line, "end_line": s.end_line})
}

impl Packet {
    pub fn to_value(&self) -> Value {
        json!({
            "target": site_json(&self.target),
            "source": self.source,
            "source_lines_omitted": self.source_lines_omitted,
            "callees": self.callees.iter().map(|c| json!({
                "name": c.name,
                "definitions": c.definitions.iter().map(site_json).collect::<Vec<_>>(),
                "more_definitions": c.more_definitions,
            })).collect::<Vec<_>>(),
            "callees_omitted": self.callees_omitted,
            "callers": self.callers.iter().map(site_json).collect::<Vec<_>>(),
            "callers_omitted": self.callers_omitted,
        })
    }
}
