//! `ds diagnostics list` and `ds diagnostics clear`: `interfaces/cli/commands/diagnostics.py`
//! over the JSONL files `core/telemetry/diagnostics.py` appends to.
//!
//! The directory is `DS_DIAGNOSTICS_DIR`, else `<home>/state/diagnostics`. `list` reads every
//! `*.jsonl` there in `sorted(Path)` order (case-insensitive on Windows, as `PureWindowsPath`
//! compares), keeps the lines that parse to an object, sorts newest `ts` first (a stable sort,
//! so equal stamps stay in file order) and cuts to `--limit`. Python catches any error inside
//! a file and moves on to the next, which means entries read before the bad line are kept; so
//! does this. A `ts` that is not text makes Python's sort raise (or order by a type this does
//! not model), so such a log is declined.

use std::path::PathBuf;

use ds_authority::pyjson::{loads, LoadError, PyJson};
use ds_authority::pytext;

use crate::args::{parse, small_int, value};
use crate::pyout::{dict, dumps, int, printed, string};
use crate::{locate, Answer, Ctx};

const CATEGORIES: &[&str] = &["failure", "anomaly", "performance"];

fn directory(home: Option<&str>, ctx: &Ctx) -> Option<PathBuf> {
    if let Some(dir) = ctx.set("DS_DIAGNOSTICS_DIR") {
        return Some(PathBuf::from(dir)).map(|p| if p.is_absolute() { p } else { ctx.cwd.join(p) });
    }
    Some(locate(home, ctx)?.home.join("state").join("diagnostics"))
}

/// The `*.jsonl` entries of the directory as `(file name, stem)`, in directory order.
/// `Path.glob("*.jsonl")` matches a directory or a hidden name too, and on Windows ignores case.
fn jsonl_files(dir: &PathBuf) -> Vec<(String, String)> {
    let Ok(read) = std::fs::read_dir(dir) else {
        return Vec::new();
    };
    read.filter_map(|e| e.ok())
        .filter_map(|e| e.file_name().into_string().ok())
        .filter(|name| {
            if cfg!(windows) {
                name.to_lowercase().ends_with(".jsonl")
            } else {
                name.ends_with(".jsonl")
            }
        })
        .map(|name| {
            // `Path.stem`: the name without its last suffix (a name that is only a suffix has none).
            let stem = if name.len() > ".jsonl".len() {
                name[..name.len() - ".jsonl".len()].to_string()
            } else {
                name.clone()
            };
            (name, stem)
        })
        .collect()
}

/// `sorted(paths)`: `PureWindowsPath` compares case-folded, `PurePosixPath` as written.
fn path_order(name: &str) -> String {
    if cfg!(windows) {
        name.to_lowercase()
    } else {
        name.to_string()
    }
}

pub fn list(home: Option<&str>, rest: &[String], ctx: &Ctx) -> Option<Answer> {
    let parsed = parse(
        rest,
        &[value("--source"), value("--category"), value("--limit")],
        0,
    )?;
    let source = parsed.value("--source").filter(|s| !s.is_empty());
    let category = match parsed.value("--category") {
        Some(c) if CATEGORIES.contains(&c) => Some(c),
        Some(_) => return None, // argparse: invalid choice, a usage error
        None => None,
    };
    let limit = match parsed.value("--limit") {
        Some(text) => usize::try_from(small_int(text)?).ok()?,
        None => 50,
    };
    let dir = directory(home, ctx)?;

    let mut entries: Vec<(String, PyJson)> = Vec::new(); // (ts, entry)
    if dir.exists() {
        let mut files = jsonl_files(&dir);
        if let Some(filter) = source {
            files.retain(|(_, stem)| stem.contains(filter));
        }
        files.sort_by_key(|(name, _)| path_order(name));
        for (name, _) in files {
            let Ok(bytes) = std::fs::read(dir.join(&name)) else {
                continue;
            };
            let Ok(text) = String::from_utf8(bytes) else {
                continue; // read_text raised: the whole file is skipped
            };
            for line in pytext::splitlines(&text) {
                let line = pytext::strip(line);
                if line.is_empty() {
                    continue;
                }
                let entry = match loads(line) {
                    Ok(entry) => entry,
                    Err(LoadError::Decode(_)) => break, // json.loads raised: the rest is skipped
                    Err(LoadError::Unsupported(_)) => return None,
                };
                let PyJson::Dict(mut items) = entry else {
                    break; // `.get` on a non-object raised AttributeError, caught the same way
                };
                if let Some(wanted) = category {
                    let got = items.iter().find(|(k, _)| k == "category").map(|(_, v)| v);
                    if got != Some(&PyJson::Str(wanted.to_string())) {
                        continue;
                    }
                }
                let ts = match items.iter().find(|(k, _)| k == "ts").map(|(_, v)| v) {
                    None => String::new(),
                    Some(PyJson::Str(s)) => s.clone(),
                    Some(_) => return None,
                };
                // `entry["_file"] = path.name`: replaces in place when the key exists.
                match items.iter_mut().find(|(k, _)| k == "_file") {
                    Some(slot) => slot.1 = string(&name),
                    None => items.push(("_file".into(), string(&name))),
                }
                entries.push((ts, PyJson::Dict(items)));
            }
        }
    }
    // `sort(key=ts, reverse=True)` is stable: equal stamps keep their order.
    entries.sort_by(|a, b| b.0.cmp(&a.0));
    entries.truncate(limit);
    let count = entries.len() as i64;
    let doc = dict([
        ("ok", PyJson::Bool(true)),
        ("count", int(count)),
        (
            "entries",
            PyJson::List(entries.into_iter().map(|(_, e)| e).collect()),
        ),
    ]);
    Answer::out(printed(&dumps(&doc, Some(2), false)))
}

pub fn clear(home: Option<&str>, rest: &[String], ctx: &Ctx) -> Option<Answer> {
    let parsed = parse(rest, &[value("--source")], 0)?;
    let source = parsed.value("--source").filter(|s| !s.is_empty());
    let dir = directory(home, ctx)?;
    let mut cleared: Vec<PyJson> = Vec::new();
    if dir.exists() {
        // `diag_dir.glob(...)` is unsorted: the order the directory yields, as here.
        for (name, stem) in jsonl_files(&dir) {
            if let Some(filter) = source {
                if !stem.contains(filter) {
                    continue;
                }
            }
            if std::fs::write(dir.join(&name), b"").is_ok() {
                cleared.push(string(&name));
            }
        }
    }
    let doc = dict([
        ("ok", PyJson::Bool(true)),
        ("cleared", PyJson::List(cleared)),
    ]);
    Answer::out(printed(&dumps(&doc, Some(2), false)))
}
