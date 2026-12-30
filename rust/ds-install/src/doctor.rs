//! The checks of `ds doctor` that read files and nothing of the Python source tree
//! (`core/health/doctor_checks.py`): failed events, stray databases, the dispatcher hook in the
//! Claude settings (and its retirement), and whether the installed version is the code at hand.
//!
//! Each function returns what Python's returns, as the same JSON value, and carries Python's
//! error behaviour: where Python swallows an exception into a default (`except Exception`), so
//! does the port; where Python lets it propagate, or where the port cannot reproduce Python's
//! reading of a file byte for byte (JSON that `serde_json` is stricter about, a file name that is
//! not UTF-8, a link Python would or would not follow), the port declines with [`Declined`] and
//! writes nothing.
//!
//! Not here, and why (`rust/CUTOVER.md`): schema coherence and the pack work-order types audit
//! the Python source tree; the overhead and installed-app checks need the Python code root; the
//! main-CI check asks `gh`.

use std::fs;
use std::path::{Path, PathBuf};

use serde_json::{json, Map, Value};

use crate::backup::Declined;
use crate::pyfmt::dumps_ordered;
use crate::runtime::{installed_version, read_text};

/// What marks a hook command as the retired Dream Studio dispatcher or hook emitter.
const DISPATCHER_MARKERS: [&str; 7] = [
    "hooks\\dispatch\\hooks.py",
    "hooks/dispatch/hooks.py",
    "runtime/dispatch/hooks",
    "-m runtime.dispatch.hooks",
    "'dispatch'/'hooks.py'",
    "-m emitters.claude_code.run",
    "emitters/claude_code/run.py",
];

/// `json.loads(text)` for the documents Python and `serde_json` read alike. `Ok(None)` is a text
/// Python also rejects; `Err` is one `serde_json` rejects and Python may read.
fn loads(text: &str) -> Result<Option<Value>, Declined> {
    if longest_digit_run(text) > 4000 {
        // Python refuses integers of more than 4300 digits; `serde_json` reads them as floats.
        return Err(Declined("a number with thousands of digits".into()));
    }
    match serde_json::from_str::<Value>(text) {
        Ok(value) => Ok(Some(value)),
        Err(e) => {
            let message = e.to_string();
            let python_reads_it = message.contains("recursion limit")
                || message.contains("out of range")
                || message.contains("surrogate")
                || message.contains("hex escape")
                || text.contains("NaN")
                || text.contains("Infinity");
            if python_reads_it {
                Err(Declined(format!("JSON only Python reads: {message}")))
            } else {
                Ok(None)
            }
        }
    }
}

fn longest_digit_run(text: &str) -> usize {
    let mut best = 0;
    let mut run = 0;
    for b in text.bytes() {
        if b.is_ascii_digit() {
            run += 1;
            best = best.max(run);
        } else {
            run = 0;
        }
    }
    best
}

/// `m in command` for a JSON value, as Python evaluates it; `None` where it raises.
fn mentions_marker(command: &Value) -> Option<bool> {
    match command {
        Value::String(s) => Some(DISPATCHER_MARKERS.iter().any(|m| s.contains(m))),
        Value::Array(items) => Some(
            DISPATCHER_MARKERS
                .iter()
                .any(|m| items.iter().any(|i| i.as_str() == Some(m))),
        ),
        Value::Object(map) => Some(DISPATCHER_MARKERS.iter().any(|m| map.contains_key(*m))),
        _ => None,
    }
}

/// `_check_dispatcher_hooks(claude_dir)`: is the retired dispatcher still a `UserPromptSubmit`
/// hook in `<claude_dir>/settings.json`? Any failure along the way is `false`, as in Python.
pub fn dispatcher_hooks_present(claude_dir: &Path) -> Result<bool, Declined> {
    let path = claude_dir.join("settings.json");
    if !path.is_file() {
        return Ok(false);
    }
    let Ok(bytes) = fs::read(&path) else {
        return Ok(false);
    };
    let Ok(text) = String::from_utf8(bytes) else {
        return Ok(false);
    };
    // `read_text` is a text-mode read: a lone `\r` is a newline, which JSON only sees as white
    // space (or inside a string, where it is an error either way).
    let text = text.replace("\r\n", "\n").replace('\r', "\n");
    let Some(data) = loads(&text)? else {
        return Ok(false);
    };
    Ok(walk_for_dispatcher(&data).unwrap_or(false))
}

/// The walk of `_check_dispatcher_hooks`; `None` is the exception Python catches.
fn walk_for_dispatcher(data: &Value) -> Option<bool> {
    let hooks_section = match data.as_object()?.get("hooks") {
        None => return Some(false),
        Some(h) => h.as_object()?,
    };
    let entries = match hooks_section.get("UserPromptSubmit") {
        None => return Some(false),
        Some(Value::Array(items)) => items,
        Some(Value::Object(m)) if m.is_empty() => return Some(false),
        Some(Value::String(s)) if s.is_empty() => return Some(false),
        Some(_) => return None,
    };
    for entry in entries {
        let hooks = match entry.as_object()?.get("hooks") {
            None => continue,
            Some(Value::Array(items)) => items,
            Some(Value::Object(m)) if m.is_empty() => continue,
            Some(Value::String(s)) if s.is_empty() => continue,
            Some(_) => return None,
        };
        for h in hooks {
            let command = h.as_object()?.get("command");
            let found = match command {
                None => false,
                Some(c) => mentions_marker(c)?,
            };
            if found {
                return Some(true);
            }
        }
    }
    Some(false)
}

/// Python truthiness of a JSON value.
fn truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

fn numbers_are_integers(value: &Value) -> bool {
    match value {
        Value::Number(n) => n.is_i64() || n.is_u64(),
        Value::Array(items) => items.iter().all(numbers_are_integers),
        Value::Object(map) => map.values().all(numbers_are_integers),
        _ => true,
    }
}

/// `retire_studio_hooks(claude_dir)`: remove Dream Studio's hook groups from
/// `<claude_dir>/settings.json` and return how many. The file is rewritten, as
/// `json.dumps(data, indent=2) + "\n"` through `write_text`, only when something was removed.
///
/// Python raises on every shape it does not expect (and has written nothing by then); so does the
/// port, as a decline.
pub fn retire_studio_hooks(claude_dir: &Path) -> Result<usize, Declined> {
    let path = claude_dir.join("settings.json");
    if !path.is_file() {
        return Ok(0);
    }
    let text = read_text(&path)?.ok_or_else(|| Declined("settings.json is not readable".into()))?;
    let Some(mut data) = loads(&text)? else {
        return Err(Declined("settings.json is not JSON: Python raises".into()));
    };
    let Value::Object(top) = &mut data else {
        return Err(Declined(
            "settings.json is not an object: Python raises".into(),
        ));
    };
    let Some(Value::Object(hooks_section)) = top.get_mut("hooks") else {
        return Ok(0);
    };
    let mut removed = 0usize;
    for (_event, groups) in hooks_section.iter_mut() {
        let items: Vec<Value> = match groups {
            Value::Array(items) => items.clone(),
            Value::Object(m) if m.is_empty() => vec![],
            Value::String(s) if s.is_empty() => vec![],
            _ => return Err(Declined("an event that is not a list of groups".into())),
        };
        let mut kept = vec![];
        for group in items {
            let Value::Object(g) = &group else {
                return Err(Declined("a hook group that is not an object".into()));
            };
            let mut commands: Vec<String> = vec![];
            match g.get("hooks") {
                None => {}
                Some(Value::Array(hooks)) => {
                    for h in hooks {
                        let Value::Object(h) = h else {
                            return Err(Declined("a hook that is not an object".into()));
                        };
                        match h.get("command") {
                            None => commands.push(String::new()),
                            Some(Value::String(s)) => commands.push(s.clone()),
                            // `str(None)`, `str(True)` and `str(3)` hold no marker.
                            Some(Value::Null | Value::Bool(_) | Value::Number(_)) => {
                                commands.push(String::new())
                            }
                            Some(_) => {
                                return Err(Declined("a command Python prints with repr".into()))
                            }
                        }
                    }
                }
                Some(Value::Object(m)) if m.is_empty() => {}
                Some(Value::String(s)) if s.is_empty() => {}
                Some(_) => return Err(Declined("a group whose hooks are not a list".into())),
            }
            let managed = g.get("dream_studio_managed").is_some_and(truthy);
            let ours = managed
                || commands
                    .iter()
                    .any(|c| DISPATCHER_MARKERS.iter().any(|m| c.contains(m)));
            if ours {
                removed += 1;
            } else {
                kept.push(group);
            }
        }
        *groups = Value::Array(kept);
    }
    if removed == 0 {
        return Ok(0);
    }
    if !numbers_are_integers(&data) {
        return Err(Declined(
            "a number Python would print differently (a float)".into(),
        ));
    }
    let mut out = dumps_ordered(&data);
    out.push('\n');
    if cfg!(windows) {
        out = out.replace('\n', "\r\n");
    }
    fs::write(&path, out).map_err(|e| Declined(format!("{}: {e}", path.display())))?;
    Ok(removed)
}

/// `Path.suffix == ".json"`: the suffix runs from the last dot unless that is the first or the
/// last character, so a name that is only `.json` has none and `..json` has.
fn suffix_is_json(name: &[u8]) -> bool {
    name.len() > ".json".len() && name.ends_with(b".json")
}

/// `_check_failed_events(home)`: how many `*.json` files wait in `<home>/events/failed`.
pub fn failed_events(home: &Path) -> Value {
    let count = (|| {
        let dir = home.join("events").join("failed");
        if !dir.is_dir() {
            return 0;
        }
        let Ok(entries) = fs::read_dir(&dir) else {
            return 0;
        };
        let mut n = 0u64;
        for entry in entries {
            let Ok(entry) = entry else { return 0 };
            if entry.path().is_file() && suffix_is_json(entry.file_name().as_encoded_bytes()) {
                n += 1;
            }
        }
        n
    })();
    json!({ "count": count })
}

/// The directories of the home whose `*.db` files are expected state.
const EXPECTED_DB_DIRNAMES: [&str; 3] = ["state", "diagnostics", "backups"];

fn same_name(a: &str, b: &str) -> bool {
    if cfg!(windows) {
        a.to_lowercase() == b.to_lowercase()
    } else {
        a == b
    }
}

/// Python's `str(path)` for a path built on `home`: Windows spells separators with backslashes.
fn spelled(path: &Path) -> Option<String> {
    let text = path.to_str()?;
    Some(if cfg!(windows) {
        text.replace('/', "\\")
    } else {
        text.to_string()
    })
}

/// `_check_stale_dbs(home)`: databases anywhere under the home outside the expected directories.
///
/// `Path.rglob("*.db")` visits a directory, then its sub-directories in the order the file
/// system lists them, and does not follow symbolic links. A link, or on Windows any link or
/// junction (Python's `DirEntry` treats those differently from `std`), is declined; so is a name
/// that is not UTF-8.
pub fn stale_dbs(home: &Path) -> Result<Value, Declined> {
    let mut found: Vec<PathBuf> = vec![];
    walk(home, home, &mut found)?;
    let stale: Vec<String> = found
        .iter()
        .map(|p| spelled(p).ok_or_else(|| Declined("a path that is not UTF-8".into())))
        .collect::<Result<_, _>>()?;
    let ok = stale.is_empty();
    Ok(json!({ "stale_dbs": stale, "ok": ok }))
}

fn walk(home: &Path, dir: &Path, found: &mut Vec<PathBuf>) -> Result<(), Declined> {
    let Ok(read) = fs::read_dir(dir) else {
        return Ok(()); // rglob yields nothing under a directory it cannot list
    };
    let mut entries = vec![];
    for entry in read {
        match entry {
            Ok(e) => entries.push(e),
            Err(_) => return Ok(()),
        }
    }
    let mut subdirs = vec![];
    for entry in &entries {
        let path = entry.path();
        let name = entry.file_name();
        let Some(name) = name.to_str() else {
            return Err(Declined("a file name that is not UTF-8".into()));
        };
        let file_type = entry
            .file_type()
            .map_err(|e| Declined(format!("{}: {e}", path.display())))?;
        if file_type.is_symlink() && cfg!(windows) {
            return Err(Declined("a link or junction under the home".into()));
        }
        let matches = if cfg!(windows) {
            name.to_lowercase().ends_with(".db")
        } else {
            name.ends_with(".db")
        };
        if matches {
            // Python: `db_file.is_relative_to(home / name)` for an expected name.
            let inside_expected = path
                .strip_prefix(home)
                .ok()
                .and_then(|rel| rel.components().next())
                .and_then(|c| c.as_os_str().to_str())
                .is_some_and(|top| EXPECTED_DB_DIRNAMES.iter().any(|e| same_name(e, top)));
            if !inside_expected {
                found.push(path.clone());
            }
        }
        if file_type.is_dir() && !file_type.is_symlink() {
            subdirs.push(path);
        }
    }
    for sub in subdirs {
        walk(home, &sub, found)?;
    }
    Ok(())
}

/// `_code_sha(source_root)` where it needs neither `git` nor a checkout: the `sha` of the
/// nearest `app.json` above the code. A checkout (a `.git` beside the code and no `app.json`
/// above) is declined: Python asks `git rev-parse HEAD`.
pub fn code_sha(source_root: &Path) -> Result<Option<String>, Declined> {
    for parent in source_root.ancestors().skip(1) {
        let record = parent.join("app.json");
        if record.is_file() {
            let text = read_text(&record)?.ok_or_else(|| Declined("app.json unreadable".into()))?;
            let Some(Value::Object(doc)) = loads(&text)? else {
                return Err(Declined("app.json is not an object: Python raises".into()));
            };
            return Ok(match doc.get("sha") {
                Some(Value::String(s)) if !s.is_empty() => Some(s.clone()),
                _ => None,
            });
        }
    }
    if !source_root.join(".git").exists() {
        return Ok(None);
    }
    Err(Declined("the commit of a checkout comes from git".into()))
}

/// `_check_version_current(source_root, home)`.
pub fn version_current(source_root: &Path, home: &Path) -> Result<Value, Declined> {
    let repo_ver = read_text(&source_root.join("VERSION"))?.map(|t| t.trim().to_string());
    let (installed_ver, installed_sha) = installed_version(home)?;
    let code_sha = code_sha(source_root)?;
    let (current, reason): (Value, Value) = match (&repo_ver, &installed_ver) {
        (None, _) => (json!(false), json!("no VERSION here")),
        (_, None) => (json!(false), json!("nothing installed in this home")),
        (Some(repo), Some(installed)) if repo != installed => (
            json!(false),
            json!(format!("installed {installed}, this code is {repo}")),
        ),
        _ => match (&installed_sha, &code_sha) {
            (Some(installed), Some(code)) if !installed.is_empty() && !code.is_empty() => {
                if installed == code {
                    (json!(true), Value::Null)
                } else {
                    let ten = |s: &str| s.chars().take(10).collect::<String>();
                    (
                        json!(false),
                        json!(format!(
                            "installed commit {}, this code is {}",
                            ten(installed),
                            ten(code)
                        )),
                    )
                }
            }
            _ => (
                Value::Null,
                json!(if installed_sha.as_deref().unwrap_or("").is_empty() {
                    "installed-version records no commit (an install older than ds self-install)"
                } else {
                    "the commit of this code is unknown"
                }),
            ),
        },
    };
    let mut doc = Map::new();
    doc.insert("repo".into(), json!(repo_ver));
    doc.insert("installed".into(), json!(installed_ver));
    doc.insert("installed_sha".into(), json!(installed_sha));
    doc.insert("code_sha".into(), json!(code_sha));
    doc.insert("current".into(), current);
    doc.insert("reason".into(), reason);
    Ok(Value::Object(doc))
}
