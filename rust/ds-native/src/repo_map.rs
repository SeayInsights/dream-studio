//! A compact map of a repository: every source file the analysis reads, with the functions it
//! defines, found by walking the tree the way `ripgrep` does (hidden files, `.gitignore` and
//! `.ignore` respected) and analysing each file once per change.
//!
//! The map is what a provider run is handed in place of "search the repository": file, function,
//! line span, parameters. A file is analysed again only when its modification time or size changed
//! since the cache was written.

use std::collections::BTreeMap;
use std::path::Path;
use std::time::UNIX_EPOCH;

use ignore::WalkBuilder;
use serde_json::{json, Value};

use crate::ast::{extract_functions, Lang};

const CACHE_VERSION: u64 = 2;

#[derive(Clone, Debug, PartialEq)]
pub struct FnEntry {
    pub qualname: String,
    pub start_line: usize,
    pub end_line: usize,
    pub params: Vec<String>,
    /// Names it calls (the last segment of each callee), sorted, without repeats.
    pub calls: Vec<String>,
}

#[derive(Clone, Debug, PartialEq)]
pub struct FileEntry {
    /// Relative to the root, with `/` separators.
    pub path: String,
    pub lang: Lang,
    pub functions: Vec<FnEntry>,
    /// Why the file could not be analysed, if it could not.
    pub error: Option<String>,
}

#[derive(Debug, Default)]
pub struct RepoMap {
    pub files: Vec<FileEntry>,
    /// Files analysed on this run.
    pub analysed: usize,
    /// Files whose entry came from the cache.
    pub cached: usize,
}

fn lang_of(name: &str) -> Option<Lang> {
    [
        Lang::Python,
        Lang::JavaScript,
        Lang::TypeScript,
        Lang::Tsx,
        Lang::Rust,
    ]
    .into_iter()
    .find(|l| l.name() == name)
}

fn to_json(e: &FileEntry) -> Value {
    json!({
        "lang": e.lang.name(),
        "error": e.error,
        "functions": e.functions.iter().map(|f| json!({
            "qualname": f.qualname, "start_line": f.start_line,
            "end_line": f.end_line, "params": f.params, "calls": f.calls,
        })).collect::<Vec<_>>(),
    })
}

impl RepoMap {
    /// The map as the command line prints it: each file with its path, then the run's counts.
    pub fn to_value(&self) -> Value {
        json!({
            "files": self.files.iter().map(|e| {
                let mut v = to_json(e);
                v["path"] = json!(e.path);
                v
            }).collect::<Vec<_>>(),
            "analysed": self.analysed,
            "cached": self.cached,
        })
    }
}

fn strings(v: &Value) -> Option<Vec<String>> {
    v.as_array()?
        .iter()
        .map(|p| p.as_str().map(String::from))
        .collect()
}

fn from_json(path: &str, v: &Value) -> Option<FileEntry> {
    let functions = v["functions"]
        .as_array()?
        .iter()
        .map(|f| {
            Some(FnEntry {
                qualname: f["qualname"].as_str()?.to_string(),
                start_line: f["start_line"].as_u64()? as usize,
                end_line: f["end_line"].as_u64()? as usize,
                params: strings(&f["params"])?,
                calls: strings(&f["calls"])?,
            })
        })
        .collect::<Option<Vec<_>>>()?;
    Some(FileEntry {
        path: path.to_string(),
        lang: lang_of(v["lang"].as_str()?)?,
        functions,
        error: v["error"].as_str().map(String::from),
    })
}

fn analyse(lang: Lang, path: &str, abs: &Path) -> FileEntry {
    let bytes = match std::fs::read(abs) {
        Ok(b) => b,
        Err(e) => {
            return FileEntry {
                path: path.into(),
                lang,
                functions: Vec::new(),
                error: Some(e.to_string()),
            }
        }
    };
    let text = String::from_utf8_lossy(&bytes);
    let text = text.replace("\r\n", "\n").replace('\r', "\n");
    match extract_functions(lang, &text, path) {
        Ok(fns) => FileEntry {
            path: path.into(),
            lang,
            functions: fns
                .into_iter()
                .map(|f| FnEntry {
                    qualname: f.qualname,
                    start_line: f.start_line,
                    end_line: f.end_line,
                    params: f.params,
                    calls: f.calls,
                })
                .collect(),
            error: None,
        },
        Err(e) => FileEntry {
            path: path.into(),
            lang,
            functions: Vec::new(),
            error: Some(e.to_string()),
        },
    }
}

/// Map `root`. With a `cache` path, entries of unchanged files are reused and the cache is
/// rewritten when anything changed.
pub fn repo_map(root: &Path, cache: Option<&Path>) -> std::io::Result<RepoMap> {
    let old: BTreeMap<String, Value> = cache
        .and_then(|p| std::fs::read(p).ok())
        .and_then(|b| serde_json::from_slice::<Value>(&b).ok())
        .filter(|v| v["version"] == CACHE_VERSION)
        .and_then(|v| v["files"].as_object().cloned())
        .map(|m| m.into_iter().collect())
        .unwrap_or_default();

    let mut found: Vec<(String, Lang, std::path::PathBuf)> = Vec::new();
    for entry in WalkBuilder::new(root).require_git(false).build() {
        let entry = entry.map_err(std::io::Error::other)?;
        if !entry.file_type().is_some_and(|t| t.is_file()) {
            continue;
        }
        let Some(lang) = Lang::from_path(entry.path()) else {
            continue;
        };
        let rel = entry
            .path()
            .strip_prefix(root)
            .unwrap_or(entry.path())
            .to_string_lossy()
            .replace('\\', "/");
        found.push((rel, lang, entry.path().to_path_buf()));
    }
    found.sort_by(|a, b| a.0.cmp(&b.0));

    let mut map = RepoMap::default();
    let mut fresh = serde_json::Map::new();
    for (rel, lang, abs) in found {
        let meta = std::fs::metadata(&abs)?;
        let mtime = meta
            .modified()?
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos() as u64)
            .unwrap_or(0);
        let reused = old
            .get(&rel)
            .filter(|v| v["mtime_ns"] == mtime && v["size"] == meta.len())
            .and_then(|v| from_json(&rel, &v["entry"]));
        let entry = match reused {
            Some(e) => {
                map.cached += 1;
                e
            }
            None => {
                map.analysed += 1;
                analyse(lang, &rel, &abs)
            }
        };
        fresh.insert(
            rel,
            json!({"mtime_ns": mtime, "size": meta.len(), "entry": to_json(&entry)}),
        );
        map.files.push(entry);
    }
    if let Some(p) = cache {
        let unchanged = map.analysed == 0 && fresh.len() == old.len();
        if !unchanged {
            if let Some(dir) = p.parent() {
                std::fs::create_dir_all(dir)?;
            }
            let doc = json!({"version": CACHE_VERSION, "files": fresh});
            std::fs::write(p, serde_json::to_vec(&doc).map_err(std::io::Error::other)?)?;
        }
    }
    Ok(map)
}
