//! Is a hook command one Dream Studio wrote? Decided by its exact shape, never by a substring.
//!
//! The port of `core/health/studio_hook_command.py`, which carries the reasoning. A command is
//! split at its unquoted shell control operators and is Studio's only when every segment is. A
//! segment is Studio's only when it is a Python interpreter, its flags, and then one of
//!
//! * `-m <module>` where the module is exactly one of the table's `modules`;
//! * a script whose path ends, component by component, in one of its `scripts` (the first
//!   argument that is not a flag is the script);
//! * a script that is one of `hooks_dir_files` under `<claude_dir>/hooks/` that no longer exists
//!   or carries the old installer's signature, or, anywhere else, an absolute path to a file that
//!   exists and carries it;
//! * `-c <code>` where the code is exactly the table's `one_liner` with one of its paths.
//!
//! The table is `core/health/studio_hook_targets.json`, the file Python reads, embedded here at
//! build time. `tests/studio_hook_cases.rs` and `tests/unit/health/test_studio_hook_command.py`
//! run one list of commands and answers (`tests/unit/health/studio_hook_cases.json`) through each
//! implementation.
//!
//! Case is ignored when the host is Windows (`windows`), and for a path spelled as a Windows path
//! (a backslash or a drive letter) wherever it is read. Only ASCII letters fold.

use std::fs;
use std::io::Read;
use std::sync::OnceLock;

use serde_json::Value;

const TARGETS_JSON: &str = include_str!("../../../core/health/studio_hook_targets.json");

/// Flags that take the next word as their value.
const FLAGS_WITH_A_VALUE: [&str; 3] = ["-W", "-X", "--check-hash-based-pycs"];

const HEAD_BYTES: u64 = 4096;

/// How a file's head is read: the file system, or a table in a test.
pub type HeadOf<'a> = &'a dyn Fn(&str) -> Option<String>;

enum Piece {
    Literal(String),
    Var,
    Path,
    Args,
}

struct Targets {
    modules: Vec<String>,
    scripts: Vec<Vec<String>>,
    hooks_dir_files: Vec<(Vec<String>, String)>,
    stub_marker: String,
    one_liner: Vec<Piece>,
    one_liner_paths: Vec<String>,
}

fn strings(table: &Value, key: &str) -> Vec<String> {
    table[key]
        .as_array()
        .unwrap_or_else(|| panic!("studio_hook_targets.json has no list `{key}`"))
        .iter()
        .map(|v| v.as_str().expect("a table entry is text").to_string())
        .collect()
}

fn template(text: &str) -> Vec<Piece> {
    let mut pieces = vec![];
    let mut rest = text;
    while let Some(open) = rest.find('{') {
        let close = rest[open..].find('}').expect("a placeholder closes") + open;
        if open > 0 {
            pieces.push(Piece::Literal(rest[..open].to_string()));
        }
        pieces.push(match &rest[open..=close] {
            "{v}" => Piece::Var,
            "{path}" => Piece::Path,
            "{args}" => Piece::Args,
            other => panic!("unknown placeholder {other}"),
        });
        rest = &rest[close + 1..];
    }
    if !rest.is_empty() {
        pieces.push(Piece::Literal(rest.to_string()));
    }
    pieces
}

fn targets() -> &'static Targets {
    static TARGETS: OnceLock<Targets> = OnceLock::new();
    TARGETS.get_or_init(|| {
        let table: Value =
            serde_json::from_str(TARGETS_JSON).expect("studio_hook_targets.json is JSON");
        Targets {
            modules: strings(&table, "modules"),
            scripts: strings(&table, "scripts")
                .iter()
                .map(|s| s.split('/').map(str::to_string).collect())
                .collect(),
            hooks_dir_files: table["hooks_dir_files"]
                .as_object()
                .expect("hooks_dir_files is an object")
                .iter()
                .map(|(name, signature)| {
                    (
                        name.split('/').map(str::to_string).collect(),
                        signature.as_str().expect("a signature is text").to_string(),
                    )
                })
                .collect(),
            stub_marker: table["retired_stub_marker"]
                .as_str()
                .expect("retired_stub_marker is text")
                .to_string(),
            one_liner: template(table["one_liner"].as_str().expect("one_liner is text")),
            one_liner_paths: strings(&table, "one_liner_paths"),
        }
    })
}

fn is_space(c: char) -> bool {
    matches!(c, ' ' | '\t' | '\r' | '\x0b' | '\x0c')
}

fn is_operator(c: char) -> bool {
    matches!(c, ';' | '|' | '&' | '<' | '>' | '\n' | '`')
}

/// The commands of `command`, each as its shell words: single and double quotes group (and hide
/// an operator), a backslash is just a character, an unclosed quote runs to the end, and an
/// operator outside quotes (or `$(`) ends the segment.
fn segments(command: &str) -> Vec<Vec<String>> {
    let chars: Vec<char> = command.chars().collect();
    let mut segments: Vec<Vec<String>> = vec![vec![]];
    let mut word = String::new();
    let mut started = false;
    let mut quote: Option<char> = None;
    let mut i = 0;
    while i < chars.len() {
        let ch = chars[i];
        i += 1;
        if let Some(q) = quote {
            if ch == q {
                quote = None;
            } else {
                word.push(ch);
            }
            continue;
        }
        let operator = is_operator(ch) || (ch == '$' && chars.get(i) == Some(&'('));
        if operator || is_space(ch) {
            if started {
                segments.last_mut().unwrap().push(std::mem::take(&mut word));
                started = false;
            }
            if operator {
                segments.push(vec![]);
                if ch == '$' {
                    i += 1;
                }
            }
        } else if ch == '"' || ch == '\'' {
            quote = Some(ch);
            started = true;
        } else {
            word.push(ch);
            started = true;
        }
    }
    if started {
        segments.last_mut().unwrap().push(word);
    }
    segments.into_iter().filter(|s| !s.is_empty()).collect()
}

fn components(path: &str) -> Vec<&str> {
    path.split(['\\', '/'])
        .filter(|part| !part.is_empty() && *part != ".")
        .collect()
}

fn drive_letter(path: &str) -> bool {
    let b = path.as_bytes();
    b.len() >= 2 && b[0].is_ascii_alphabetic() && b[1] == b':'
}

fn windows_spelled(path: &str) -> bool {
    path.contains('\\') || drive_letter(path)
}

fn absolute(path: &str) -> bool {
    path.starts_with(['/', '\\']) || drive_letter(path)
}

/// `python`, `python3`, `python3.12`, `python3.13t`, `pythonw`, `py`, with or without `.exe`, in
/// any case.
fn is_interpreter(program: &str) -> bool {
    let Some(last) = components(program).last().map(|c| c.to_ascii_lowercase()) else {
        return false;
    };
    let base = last.strip_suffix(".exe").unwrap_or(&last);
    if base == "py" {
        return true;
    }
    let Some(rest) = base.strip_prefix("python") else {
        return false;
    };
    let rest = rest.strip_suffix('w').unwrap_or(rest);
    if rest.is_empty() {
        return true;
    }
    let version = rest.strip_suffix('t').unwrap_or(rest);
    !version.is_empty()
        && version
            .split('.')
            .all(|n| !n.is_empty() && n.bytes().all(|b| b.is_ascii_digit()))
}

/// The first 4 KiB of the file at `path` as text, or `None` when it cannot be read.
pub fn read_head(path: &str) -> Option<String> {
    let mut bytes = vec![];
    fs::File::open(path)
        .ok()?
        .take(HEAD_BYTES)
        .read_to_end(&mut bytes)
        .ok()?;
    Some(String::from_utf8_lossy(&bytes).into_owned())
}

fn carries_signature(head: &str, signature: &str) -> bool {
    head.starts_with(&targets().stub_marker) || head.contains(signature)
}

fn fold_all(parts: &[&str], fold: bool) -> Vec<String> {
    parts
        .iter()
        .map(|c| {
            if fold {
                c.to_ascii_lowercase()
            } else {
                c.to_string()
            }
        })
        .collect()
}

fn is_studio_script(path: &str, windows: bool, claude_dir: Option<&str>, head_of: HeadOf) -> bool {
    let fold = windows || windows_spelled(path);
    let have = fold_all(&components(path), fold);
    let t = targets();
    if t.scripts
        .iter()
        .any(|want| have.len() >= want.len() && have[have.len() - want.len()..] == want[..])
    {
        return true;
    }
    for (name, signature) in &t.hooks_dir_files {
        let mut want = vec!["hooks".to_string()];
        want.extend(name.iter().cloned());
        if have.len() < want.len() || have[have.len() - want.len()..] != want[..] {
            continue;
        }
        if let Some(dir) = claude_dir {
            let root = fold_all(&components(dir), fold);
            if have[..have.len() - want.len()] == root[..] {
                return match head_of(path) {
                    None => true,
                    Some(head) => carries_signature(&head, signature),
                };
            }
        }
        if absolute(path) {
            if let Some(head) = head_of(path) {
                if carries_signature(&head, signature) {
                    return true;
                }
            }
        }
    }
    false
}

fn is_studio_module(module: &str, windows: bool) -> bool {
    let module = if windows {
        module.to_ascii_lowercase()
    } else {
        module.to_string()
    };
    targets().modules.contains(&module)
}

fn is_ident(c: char) -> bool {
    c == '_' || c.is_ascii_alphanumeric()
}

/// Whether `code` is the table's `one_liner` and nothing else, with one of its paths.
fn is_studio_one_liner(code: &str) -> bool {
    let t = targets();
    let mut pos = 0;
    let mut var: Option<String> = None;
    let mut path: Option<String> = None;
    for piece in &t.one_liner {
        let text: String = match piece {
            Piece::Literal(text) => text.clone(),
            Piece::Var => {
                if var.is_none() {
                    let rest = &code[pos..];
                    let len = rest.find(|c: char| !is_ident(c)).unwrap_or(rest.len());
                    if len == 0 || rest.starts_with(|c: char| c.is_ascii_digit()) {
                        return false;
                    }
                    var = Some(rest[..len].to_string());
                }
                var.clone().unwrap()
            }
            Piece::Path => {
                if path.is_none() {
                    match t
                        .one_liner_paths
                        .iter()
                        .find(|p| code[pos..].starts_with(p.as_str()))
                    {
                        Some(p) => path = Some(p.clone()),
                        None => return false,
                    }
                }
                path.clone().unwrap()
            }
            Piece::Args => {
                let rest = &code[pos..];
                if let Some(after) = rest.strip_prefix(",'") {
                    let letters = after
                        .find(|c: char| !c.is_ascii_alphabetic())
                        .unwrap_or(after.len());
                    if letters == 0 || !after[letters..].starts_with('\'') {
                        return false;
                    }
                    rest[..2 + letters + 1].to_string()
                } else {
                    String::new()
                }
            }
        };
        if !code[pos..].starts_with(&text) {
            return false;
        }
        pos += text.len();
    }
    pos == code.len()
}

fn is_studio_segment(
    words: &[String],
    windows: bool,
    claude_dir: Option<&str>,
    head_of: HeadOf,
) -> bool {
    if !is_interpreter(&words[0]) {
        return false;
    }
    let rest = &words[1..];
    let mut i = 0;
    while i < rest.len() {
        let word = rest[i].as_str();
        let (flag, value) = if word == "-m" || word == "-c" {
            match rest.get(i + 1) {
                Some(value) => (word, value.as_str()),
                None => return false,
            }
        } else if word.starts_with("-m") || word.starts_with("-c") {
            (&word[..2], &word[2..])
        } else if FLAGS_WITH_A_VALUE.contains(&word) {
            i += 2;
            continue;
        } else if word.starts_with('-') && word != "-" {
            i += 1;
            continue;
        } else {
            return is_studio_script(word, windows, claude_dir, head_of);
        };
        return if flag == "-m" {
            is_studio_module(value, windows)
        } else {
            is_studio_one_liner(value)
        };
    }
    false
}

/// True when `command` is a Dream Studio hook by exact shape. `claude_dir` is the config root
/// whose `settings.json` holds it (without it a script under `hooks/` is never Studio's);
/// `head_of` reads a file's head ([`read_head`] on a real file system).
pub fn is_studio_hook_command(
    command: &str,
    windows: bool,
    claude_dir: Option<&str>,
    head_of: HeadOf,
) -> bool {
    let segments = segments(command);
    !segments.is_empty()
        && segments
            .iter()
            .all(|s| is_studio_segment(s, windows, claude_dir, head_of))
}
