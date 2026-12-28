//! What Python's `print` and `json.dumps` write, over [`PyJson`], the one value type the
//! stored documents already parse into.
//!
//! * [`dumps`]: `json.dumps(value)` (separators `", "` / `": "`, `ensure_ascii`) or, with an
//!   indent, `json.dumps(value, indent=2)`; either may sort keys (`sort_keys=True`).
//! * [`text`]: the text a `print` writes: every `\n` becomes `\r\n` on Windows, where a text
//!   stream translates it.

use ds_authority::pyjson::{dumps_str, PyJson};
use ds_authority::pytext;

/// `json.dumps(value, indent=indent, sort_keys=sort_keys)` with every other default.
pub fn dumps(value: &PyJson, indent: Option<usize>, sort_keys: bool) -> String {
    let mut out = String::new();
    write(value, indent, sort_keys, 0, &mut out);
    out
}

fn write(value: &PyJson, indent: Option<usize>, sort_keys: bool, depth: usize, out: &mut String) {
    match value {
        PyJson::Null => out.push_str("null"),
        PyJson::Bool(true) => out.push_str("true"),
        PyJson::Bool(false) => out.push_str("false"),
        PyJson::Int(digits) => out.push_str(&int_text(digits)),
        PyJson::Float(f) => out.push_str(&float_text(*f)),
        PyJson::Str(s) => out.push_str(&dumps_str(s)),
        PyJson::List(items) => {
            if items.is_empty() {
                out.push_str("[]");
                return;
            }
            out.push('[');
            for (i, item) in items.iter().enumerate() {
                separator(i, indent, depth + 1, out);
                write(item, indent, sort_keys, depth + 1, out);
            }
            close(']', indent, depth, out);
        }
        PyJson::Dict(items) => {
            if items.is_empty() {
                out.push_str("{}");
                return;
            }
            let mut ordered: Vec<&(String, PyJson)> = items.iter().collect();
            if sort_keys {
                // Python compares str by code point; UTF-8 byte order is the same order.
                ordered.sort_by(|a, b| a.0.cmp(&b.0));
            }
            out.push('{');
            for (i, (key, item)) in ordered.into_iter().enumerate() {
                separator(i, indent, depth + 1, out);
                out.push_str(&dumps_str(key));
                out.push_str(": ");
                write(item, indent, sort_keys, depth + 1, out);
            }
            close('}', indent, depth, out);
        }
    }
}

fn separator(index: usize, indent: Option<usize>, depth: usize, out: &mut String) {
    match indent {
        Some(n) => {
            if index > 0 {
                out.push(',');
            }
            out.push('\n');
            out.push_str(&" ".repeat(n * depth));
        }
        None => {
            if index > 0 {
                out.push_str(", ");
            }
        }
    }
}

fn close(bracket: char, indent: Option<usize>, depth: usize, out: &mut String) {
    if let Some(n) = indent {
        out.push('\n');
        out.push_str(&" ".repeat(n * depth));
    }
    out.push(bracket);
}

/// An int as `int.__repr__` writes it (the stored decimal text may carry a `-0`).
fn int_text(digits: &str) -> String {
    let negative = digits.starts_with('-');
    let magnitude = digits.trim_start_matches('-').trim_start_matches('0');
    match (magnitude.is_empty(), negative) {
        (true, _) => "0".into(),
        (false, true) => format!("-{magnitude}"),
        (false, false) => magnitude.into(),
    }
}

/// `float.__repr__` as `json.dumps` writes it, with its three non-finite spellings.
fn float_text(f: f64) -> String {
    if f.is_nan() {
        "NaN".into()
    } else if f.is_infinite() {
        if f > 0.0 { "Infinity" } else { "-Infinity" }.into()
    } else {
        pytext::repr_float(f)
    }
}

/// A `print` of `body`: the text, a newline, and the platform's translation of every `\n`.
pub fn printed(body: &str) -> String {
    text(&format!("{body}\n"))
}

/// What a text-mode stream writes for `s`: `\n` becomes `\r\n` on Windows.
pub fn text(s: &str) -> String {
    if cfg!(windows) {
        s.replace('\n', "\r\n")
    } else {
        s.to_string()
    }
}

/// Build a dict value from `(key, value)` pairs in order.
pub fn dict<const N: usize>(pairs: [(&str, PyJson); N]) -> PyJson {
    PyJson::Dict(pairs.into_iter().map(|(k, v)| (k.to_string(), v)).collect())
}

pub fn string(s: &str) -> PyJson {
    PyJson::Str(s.to_string())
}

pub fn int(n: i64) -> PyJson {
    PyJson::Int(n.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn indent_and_sort_follow_python() {
        let v = dict([
            ("b", PyJson::List(vec![int(1), PyJson::Null])),
            ("a", dict([])),
            ("c", PyJson::List(vec![])),
            ("é", string("x\u{7f}y\u{1F600}")),
        ]);
        assert_eq!(
            dumps(&v, Some(2), true),
            "{\n  \"a\": {},\n  \"b\": [\n    1,\n    null\n  ],\n  \"c\": [],\n  \
             \"\\u00e9\": \"x\\u007fy\\ud83d\\ude00\"\n}"
        );
        assert_eq!(
            dumps(&v, None, false),
            "{\"b\": [1, null], \"a\": {}, \"c\": [], \"\\u00e9\": \"x\\u007fy\\ud83d\\ude00\"}"
        );
    }

    #[test]
    fn numbers_are_written_as_python_writes_them() {
        assert_eq!(dumps(&PyJson::Float(1.0), None, false), "1.0");
        assert_eq!(dumps(&PyJson::Float(1e-5), None, false), "1e-05");
        assert_eq!(dumps(&PyJson::Float(1e16), None, false), "1e+16");
        assert_eq!(dumps(&PyJson::Float(f64::NAN), None, false), "NaN");
        assert_eq!(
            dumps(&PyJson::Float(f64::NEG_INFINITY), None, false),
            "-Infinity"
        );
        assert_eq!(dumps(&PyJson::Int("-0".into()), None, false), "0");
    }

    #[test]
    fn print_translates_newlines_where_python_does() {
        let want = if cfg!(windows) {
            "a\r\nb\r\n"
        } else {
            "a\nb\n"
        };
        assert_eq!(printed("a\nb"), want);
    }
}
