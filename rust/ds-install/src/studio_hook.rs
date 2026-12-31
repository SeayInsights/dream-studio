//! Is a hook command one Dream Studio wrote? Decided by its exact shape, never by a substring.
//!
//! The port of `core/health/studio_hook_command.py`, which carries the reasoning. A command is
//! split at its unquoted shell control operators (a bare carriage return is one) and is Studio's
//! only when every segment is; a `#` that begins a word starts a comment that runs to the newline
//! and opens no quote. Quoting the shell could read differently from the split (a backslash before
//! a quote, a quote never closed, `$(` or a backtick inside double quotes) makes it unprovable,
//! and so kept; `cmd.exe`, under which a single quote does not group, is not read. A path no file
//! can have (it ends in a separator, `.` or `..`) is never Studio's, and a path spelled for
//! another host is never believed gone. A segment is Studio's only when it is a Python
//! interpreter, its flags, and then one of
//!
//! * `-m <module>` where the module is exactly one of the table's `modules`;
//! * a script whose path ends, component by component, in one of its `scripts` (the first
//!   argument that is not a flag is the script);
//! * a script that is one of `hooks_dir_files` under `<claude_dir>/hooks/` (both absolute) that no
//!   longer exists or is the old installer's copy (the retired stub, or the docstring), or,
//!   anywhere else, an absolute path to a file that exists and is the old copy. A file that exists
//!   and cannot be read is the user's: only a missing name is gone;
//! * `-c <code>` where the code is exactly the table's `one_liner` with one of its paths;
//!
//! or, with no interpreter, a compiled hook of the old installer (`native_commands`).
//!
//! The table is `core/health/studio_hook_targets.json`, the file Python reads, embedded here at
//! build time. `tests/studio_hook_cases.rs` and `tests/unit/health/test_studio_hook_command.py`
//! run one list of commands and answers (`tests/unit/health/studio_hook_cases.json`) through each
//! implementation.
//!
//! Case is ignored when the host is Windows (`windows`), and for a path spelled as a Windows path
//! (a backslash or a drive letter) wherever it is read. Only ASCII letters fold.

use std::fs;
use std::io::{ErrorKind, Read};
use std::sync::OnceLock;

use serde_json::Value;

const TARGETS_JSON: &str = include_str!("../../../core/health/studio_hook_targets.json");

/// Flags that take the next word as their value.
const FLAGS_WITH_A_VALUE: [&str; 3] = ["-W", "-X", "--check-hash-based-pycs"];

const HEAD_BYTES: u64 = 4096;

/// What reading a file's head found. Only a name that is not there is `Gone`; a file that is
/// there and cannot be shown to be Studio's (denied, locked, a directory, a dangling link, a pipe)
/// is `Unreadable`, and the hook that runs it is kept.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Head {
    Gone,
    Unreadable,
    Text(String),
}

/// How a file's head is read: the file system, or a table in a test.
pub type HeadOf<'a> = &'a dyn Fn(&str) -> Head;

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
    native_commands: Vec<Vec<String>>,
    native_events: Vec<String>,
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
            native_commands: strings(&table, "native_commands")
                .iter()
                .map(|s| s.split('/').map(str::to_string).collect())
                .collect(),
            native_events: strings(&table, "native_events"),
            one_liner: template(table["one_liner"].as_str().expect("one_liner is text")),
            one_liner_paths: strings(&table, "one_liner_paths"),
        }
    })
}

fn is_space(c: char) -> bool {
    matches!(c, ' ' | '\t' | '\x0b' | '\x0c')
}

/// A bare `\r` ends a command in PowerShell and is only whitespace to bash; it is read as an end.
fn is_operator(c: char) -> bool {
    matches!(c, ';' | '|' | '&' | '<' | '>' | '\n' | '\r' | '`')
}

/// The commands of `command`, each as its shell words, or `None` when it cannot be split safely.
///
/// Single and double quotes group (and hide an operator); a backslash is just a character, since
/// it is a path separator here. An operator outside quotes (or `$(` or a backtick) ends the
/// segment. A `#` that begins a word starts a comment, which runs to the next newline and opens no
/// quote (its own operators still end the segment, which only ever keeps more). Whatever the shell
/// could read differently from this reading is not split at all: a backslash before a quote, a
/// quote never closed, and `$(` or a backtick inside double quotes make the command unprovable,
/// and a command that is not provably Studio's is kept.
fn segments(command: &str) -> Option<Vec<Vec<String>>> {
    let chars: Vec<char> = command.chars().collect();
    let mut segments: Vec<Vec<String>> = vec![vec![]];
    let mut word = String::new();
    let mut started = false;
    let mut comment = false;
    let mut quote: Option<char> = None;
    let mut i = 0;
    while i < chars.len() {
        let ch = chars[i];
        i += 1;
        if ch == '\\' && matches!(chars.get(i), Some('\'') | Some('"')) {
            return None;
        }
        if let Some(q) = quote {
            if ch == q {
                quote = None;
            } else if q == '"' && (ch == '`' || (ch == '$' && chars.get(i) == Some(&'('))) {
                return None;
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
                comment = comment && ch != '\n';
            }
        } else if comment {
            word.push(ch);
            started = true;
        } else if ch == '"' || ch == '\'' {
            quote = Some(ch);
            started = true;
        } else {
            comment = ch == '#' && !started;
            word.push(ch);
            started = true;
        }
    }
    if quote.is_some() {
        return None;
    }
    if started {
        segments.last_mut().unwrap().push(word);
    }
    Some(segments.into_iter().filter(|s| !s.is_empty()).collect())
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

/// A rooted path. `C:foo` is not: it is relative to the working directory of drive C.
fn absolute(path: &str) -> bool {
    path.starts_with(['/', '\\'])
        || (drive_letter(path) && matches!(path.as_bytes().get(2), Some(b'/' | b'\\')))
}

/// False for a path no file can have: it ends in a separator or in `.`. The system answers
/// "not a directory" for a script spelled with a trailing slash when it is a file, which would
/// read as gone.
fn names_a_file(path: &str) -> bool {
    !matches!(path.rsplit(['\\', '/']).next(), Some("" | "."))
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

/// The first 4 KiB of the file at `path` as text; `Gone` when the name is not there;
/// `Unreadable` for anything else that stops it being shown to be Studio's. Only a regular file
/// is ever opened, so a pipe cannot block the doctor.
pub fn read_head(path: &str) -> Head {
    match fs::symlink_metadata(path) {
        Ok(_) => {}
        Err(e) if matches!(e.kind(), ErrorKind::NotFound | ErrorKind::NotADirectory) => {
            return Head::Gone;
        }
        Err(_) => return Head::Unreadable,
    }
    match fs::metadata(path) {
        Ok(m) if m.is_file() => {}
        _ => return Head::Unreadable,
    }
    let mut bytes = vec![];
    let Ok(file) = fs::File::open(path) else {
        return Head::Unreadable;
    };
    if file.take(HEAD_BYTES).read_to_end(&mut bytes).is_err() {
        return Head::Unreadable;
    }
    Head::Text(String::from_utf8_lossy(&bytes).into_owned())
}

/// Whether `head` is the start of a copy the old installer made: the retired stub (its marker is
/// the first text of the file), or the old script itself, an optional BOM, an optional `#!` line,
/// then a module docstring whose first line is exactly the historical one. Text that only quotes
/// the signature is the user's.
fn carries_signature(head: &str, signature: &str) -> bool {
    if head.starts_with(&targets().stub_marker) {
        return true;
    }
    let mut text = head.strip_prefix('\u{feff}').unwrap_or(head);
    if text.starts_with("#!") {
        match text.find('\n') {
            Some(newline) => text = &text[newline + 1..],
            None => return false,
        }
    }
    let lead = format!("\"\"\"{signature}.");
    match text.strip_prefix(lead.as_str()) {
        Some(rest) => rest.starts_with(['\n', '\r']) || rest.starts_with("\"\"\""),
        None => false,
    }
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
    if !names_a_file(path) {
        return false;
    }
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
        if let Some(dir) = claude_dir.filter(|d| absolute(d) && absolute(path)) {
            let root = fold_all(&components(dir), fold);
            if have[..have.len() - want.len()] == root[..] {
                return match head_of(path) {
                    // Gone only where the host can look: a path spelled for another host is not
                    // a name this system resolves.
                    Head::Gone => windows || !windows_spelled(path),
                    Head::Unreadable => false,
                    Head::Text(head) => carries_signature(&head, signature),
                };
            }
        }
        if absolute(path) {
            if let Head::Text(head) = head_of(path) {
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

/// The compiled hooks the old installer registered, by exact trailing path and arguments: the
/// program's path ends, component by component, in one of `native_commands` (`.exe` allowed on
/// the last), and it takes no argument or one event name.
fn is_native_command(words: &[String], windows: bool) -> bool {
    let t = targets();
    if words.len() > 2 || (words.len() == 2 && !t.native_events.contains(&words[1])) {
        return false;
    }
    if !names_a_file(&words[0]) {
        return false;
    }
    let fold = windows || windows_spelled(&words[0]);
    let mut have = fold_all(&components(&words[0]), fold);
    if let Some(last) = have.last_mut() {
        if let Some(stem) = last.strip_suffix(".exe") {
            *last = stem.to_string();
        }
    }
    t.native_commands
        .iter()
        .any(|want| have.len() >= want.len() && have[have.len() - want.len()..] == want[..])
}

fn is_studio_segment(
    words: &[String],
    windows: bool,
    claude_dir: Option<&str>,
    head_of: HeadOf,
) -> bool {
    if is_native_command(words, windows) {
        return true;
    }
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
    let Some(segments) = segments(command) else {
        return false;
    };
    !segments.is_empty()
        && segments
            .iter()
            .all(|s| is_studio_segment(s, windows, claude_dir, head_of))
}
