//! Is a hook command one Dream Studio wrote? Decided by its exact shape, never by a substring.
//!
//! The port of `core/health/studio_hook_command.py`, which carries the reasoning. A command is
//! Studio's only when it is a Python interpreter followed by its flags and then one of
//!
//! * `-m <module>` where the module is exactly one of the table's `modules`;
//! * a script whose path ends, component by component, in one of its `scripts`;
//! * `-c <code>` where the code calls `one_liner_call` on one of `one_liner_paths`.
//!
//! The table is `core/health/studio_hook_targets.json`, the file Python reads, embedded here at
//! build time. `tests/studio_hook_cases.rs` and `tests/unit/health/test_studio_hook_command.py`
//! run one list of commands and answers
//! (`tests/unit/health/studio_hook_cases.json`) through each implementation.
//!
//! Case is ignored when the host is Windows (`windows`), and for a path spelled as a Windows path
//! (a backslash or a drive letter) wherever it is read. Only ASCII letters fold.

use std::sync::OnceLock;

use serde_json::Value;

const TARGETS_JSON: &str = include_str!("../../../core/health/studio_hook_targets.json");

/// Flags that take the next word as their value.
const FLAGS_WITH_A_VALUE: [&str; 3] = ["-W", "-X", "--check-hash-based-pycs"];

struct Targets {
    modules: Vec<String>,
    scripts: Vec<Vec<String>>,
    one_liner_call: String,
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
            one_liner_call: table["one_liner_call"]
                .as_str()
                .expect("one_liner_call is text")
                .to_string(),
            one_liner_paths: strings(&table, "one_liner_paths"),
        }
    })
}

fn is_space(c: char) -> bool {
    matches!(c, ' ' | '\t' | '\n' | '\r' | '\x0b' | '\x0c')
}

/// The shell words of `command`: single and double quotes group, a backslash is just a character
/// (it is a path separator here), and an unclosed quote runs to the end.
fn words(command: &str) -> Vec<String> {
    let mut words = vec![];
    let mut word = String::new();
    let mut started = false;
    let mut quote: Option<char> = None;
    for ch in command.chars() {
        if let Some(q) = quote {
            if ch == q {
                quote = None;
            } else {
                word.push(ch);
            }
        } else if ch == '"' || ch == '\'' {
            quote = Some(ch);
            started = true;
        } else if is_space(ch) {
            if started {
                words.push(std::mem::take(&mut word));
                started = false;
            }
        } else {
            word.push(ch);
            started = true;
        }
    }
    if started {
        words.push(word);
    }
    words
}

fn components(path: &str) -> Vec<&str> {
    path.split(['\\', '/'])
        .filter(|part| !part.is_empty() && *part != ".")
        .collect()
}

fn windows_spelled(path: &str) -> bool {
    let b = path.as_bytes();
    path.contains('\\') || (b.len() >= 2 && b[0].is_ascii_alphabetic() && b[1] == b':')
}

/// `python`, `python3`, `python3.12`, `pythonw`, `py`, with or without `.exe`, in any case.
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
    let version = rest.strip_suffix('w').unwrap_or(rest);
    version.is_empty()
        || version
            .split('.')
            .all(|n| !n.is_empty() && n.bytes().all(|b| b.is_ascii_digit()))
}

fn is_studio_script(path: &str, windows: bool) -> bool {
    let fold = windows || windows_spelled(path);
    let have: Vec<String> = components(path)
        .iter()
        .map(|c| {
            if fold {
                c.to_ascii_lowercase()
            } else {
                c.to_string()
            }
        })
        .collect();
    targets()
        .scripts
        .iter()
        .any(|want| have.len() >= want.len() && have[have.len() - want.len()..] == want[..])
}

fn is_studio_module(module: &str, windows: bool) -> bool {
    let module = if windows {
        module.to_ascii_lowercase()
    } else {
        module.to_string()
    };
    targets().modules.contains(&module)
}

fn is_studio_one_liner(code: &str) -> bool {
    let t = targets();
    code.contains(&t.one_liner_call) && t.one_liner_paths.iter().any(|p| code.contains(p.as_str()))
}

/// True when `command` is a Dream Studio hook by exact shape.
pub fn is_studio_hook_command(command: &str, windows: bool) -> bool {
    let words = words(command);
    let Some(program) = words.first() else {
        return false;
    };
    if !is_interpreter(program) {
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
            return is_studio_script(word, windows);
        };
        return if flag == "-m" {
            is_studio_module(value, windows)
        } else {
            is_studio_one_liner(value)
        };
    }
    false
}
