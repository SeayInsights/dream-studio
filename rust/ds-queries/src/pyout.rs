//! What Python's `print(json.dumps(value, indent=2))` writes, byte for byte.
//!
//! A [`J`] is a value a query result holds: what `sqlite3` hands Python for a column (None,
//! int, float, str) plus the containers around them. [`dumps_indent2`] is `json.dumps(..,
//! indent=2)` with the defaults (`ensure_ascii`, insertion-ordered keys, `", "` item
//! separators collapsing to a comma and newline, `": "` after a key, `[]` and `{}` for empty
//! containers). [`print`] is what `print` does to the text: a trailing newline, and on
//! Windows every newline (the ones inside the document included) written as CRLF because
//! standard output is a text-mode stream.

use ds_authority::pyjson::{dumps_str, PyJson};
use ds_authority::pytext::repr_float;

/// A value a query result can hold.
#[derive(Debug, Clone, PartialEq)]
pub enum J {
    Null,
    Bool(bool),
    Int(i64),
    /// An integer of any size, as its decimal text (a parsed JSON payload can hold one).
    BigInt(String),
    Real(f64),
    Str(String),
    Arr(Vec<J>),
    /// Insertion-ordered, as a Python dict is.
    Obj(Vec<(String, J)>),
}

impl J {
    pub fn s(text: impl Into<String>) -> J {
        J::Str(text.into())
    }

    /// An object from `(key, value)` pairs in order.
    pub fn obj<const N: usize>(pairs: [(&str, J); N]) -> J {
        J::Obj(pairs.into_iter().map(|(k, v)| (k.to_string(), v)).collect())
    }

    /// Python truthiness of the value.
    pub fn truthy(&self) -> bool {
        match self {
            J::Null => false,
            J::Bool(b) => *b,
            J::Int(i) => *i != 0,
            J::BigInt(digits) => digits.trim_start_matches('-').chars().any(|c| c != '0'),
            J::Real(f) => *f != 0.0,
            J::Str(s) => !s.is_empty(),
            J::Arr(v) => !v.is_empty(),
            J::Obj(v) => !v.is_empty(),
        }
    }

    /// `value or ""`.
    pub fn or_empty(self) -> J {
        if self.truthy() {
            self
        } else {
            J::Str(String::new())
        }
    }

    pub fn as_str(&self) -> Option<&str> {
        match self {
            J::Str(s) => Some(s),
            _ => None,
        }
    }
}

impl From<&PyJson> for J {
    /// A value `json.loads` returned, as `json.dumps` will write it back.
    fn from(v: &PyJson) -> J {
        match v {
            PyJson::Null => J::Null,
            PyJson::Bool(b) => J::Bool(*b),
            PyJson::Int(digits) => J::BigInt(digits.clone()),
            PyJson::Float(f) => J::Real(*f),
            PyJson::Str(s) => J::Str(s.clone()),
            PyJson::List(items) => J::Arr(items.iter().map(J::from).collect()),
            PyJson::Dict(items) => {
                J::Obj(items.iter().map(|(k, v)| (k.clone(), J::from(v))).collect())
            }
        }
    }
}

fn real(f: f64) -> String {
    if f.is_nan() {
        "NaN".into()
    } else if f.is_infinite() {
        if f > 0.0 { "Infinity" } else { "-Infinity" }.into()
    } else {
        repr_float(f)
    }
}

fn write(value: &J, level: usize, out: &mut String) {
    match value {
        J::Null => out.push_str("null"),
        J::Bool(true) => out.push_str("true"),
        J::Bool(false) => out.push_str("false"),
        J::Int(i) => out.push_str(&i.to_string()),
        // A JSON integer is written as Python's `int.__repr__`: no leading zeros, "-0" is 0.
        J::BigInt(digits) => {
            let negative = digits.starts_with('-');
            let body = digits.trim_start_matches('-').trim_start_matches('0');
            if body.is_empty() {
                out.push('0');
            } else {
                if negative {
                    out.push('-');
                }
                out.push_str(body);
            }
        }
        J::Real(f) => out.push_str(&real(*f)),
        J::Str(s) => out.push_str(&dumps_str(s)),
        J::Arr(items) if items.is_empty() => out.push_str("[]"),
        J::Arr(items) => {
            out.push('[');
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                out.push('\n');
                out.push_str(&"  ".repeat(level + 1));
                write(item, level + 1, out);
            }
            out.push('\n');
            out.push_str(&"  ".repeat(level));
            out.push(']');
        }
        J::Obj(items) if items.is_empty() => out.push_str("{}"),
        J::Obj(items) => {
            out.push('{');
            for (i, (key, item)) in items.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                out.push('\n');
                out.push_str(&"  ".repeat(level + 1));
                out.push_str(&dumps_str(key));
                out.push_str(": ");
                write(item, level + 1, out);
            }
            out.push('\n');
            out.push_str(&"  ".repeat(level));
            out.push('}');
        }
    }
}

/// `json.dumps(value, indent=2)`.
pub fn dumps_indent2(value: &J) -> String {
    let mut out = String::new();
    write(value, 0, &mut out);
    out
}

/// What `print(text)` leaves on a text-mode standard output.
pub fn print(text: &str) -> String {
    let mut line = String::with_capacity(text.len() + 1);
    line.push_str(text);
    line.push('\n');
    if cfg!(windows) {
        line.replace('\n', "\r\n")
    } else {
        line
    }
}

/// `print(json.dumps(value, indent=2))`.
pub fn print_json(value: &J) -> String {
    print(&dumps_indent2(value))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn matches_python_indent_two() {
        let v = J::obj([
            ("ok", J::Bool(true)),
            (
                "a",
                J::Arr(vec![J::Int(1), J::obj([("b", J::Null)]), J::Arr(vec![])]),
            ),
            ("e", J::Obj(vec![])),
            ("s", J::s("caf\u{e9} \u{1f600} \u{7f} \"q\" \\ \n\t\u{1}")),
            ("f", J::Real(1e16)),
            ("g", J::Real(0.1)),
        ]);
        assert_eq!(
            dumps_indent2(&v),
            "{\n  \"ok\": true,\n  \"a\": [\n    1,\n    {\n      \"b\": null\n    },\n    []\n  ],\n  \
             \"e\": {},\n  \"s\": \"caf\\u00e9 \\ud83d\\ude00 \\u007f \\\"q\\\" \\\\ \\n\\t\\u0001\",\n  \
             \"f\": 1e+16,\n  \"g\": 0.1\n}"
        );
    }

    #[test]
    fn non_finite_floats_and_big_integers() {
        assert_eq!(dumps_indent2(&J::Real(f64::NAN)), "NaN");
        assert_eq!(dumps_indent2(&J::Real(f64::NEG_INFINITY)), "-Infinity");
        assert_eq!(dumps_indent2(&J::BigInt("-000".into())), "0");
        assert_eq!(
            dumps_indent2(&J::BigInt("123456789012345678901234567890".into())),
            "123456789012345678901234567890"
        );
    }

    #[test]
    fn print_ends_the_line_the_way_a_text_stream_does() {
        let text = print_json(&J::obj([("a", J::Int(1))]));
        if cfg!(windows) {
            assert_eq!(text, "{\r\n  \"a\": 1\r\n}\r\n");
        } else {
            assert_eq!(text, "{\n  \"a\": 1\n}\n");
        }
    }
}
