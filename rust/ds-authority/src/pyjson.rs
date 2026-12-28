//! `json.loads` as CPython 3.12 does it: the same documents accepted (including `NaN`,
//! `Infinity`, `-Infinity`, and a repeated key keeping its first position with its last
//! value), and the same error sentences with the same `line L column C (char N)` suffix.
//!
//! The close gates parse stored artifacts and quote the parser's own message when one is
//! malformed (`review-verdict.json is not valid JSON: Expecting value: line 1 column 1
//! (char 0)`), so `serde_json`'s wording would not do. This is a port of the C scanner in
//! `Modules/_json.c`; `tests/pytext_parity.rs` compares it with `json.loads` on a few
//! thousand documents, valid and mutilated.
//!
//! Not carried over: a lone surrogate produced by a `\uD800` escape (a Rust `String` cannot
//! hold one; the load is refused with `Unsupported`), and Python's recursion limit.

use std::fmt;

use crate::pytext;

/// A value `json.loads` can return.
#[derive(Debug, Clone, PartialEq)]
pub enum PyJson {
    Null,
    Bool(bool),
    /// An arbitrary-size integer, kept as its decimal text.
    Int(String),
    Float(f64),
    Str(String),
    List(Vec<PyJson>),
    /// Insertion-ordered, as a Python dict is.
    Dict(Vec<(String, PyJson)>),
}

impl PyJson {
    /// `dict.get(key)`; `None` for an absent key and for a value that is not a dict (where
    /// Python would raise `AttributeError`, which callers must have checked for).
    pub fn get(&self, key: &str) -> Option<&PyJson> {
        match self {
            PyJson::Dict(items) => items.iter().find(|(k, _)| k == key).map(|(_, v)| v),
            _ => None,
        }
    }

    pub fn is_dict(&self) -> bool {
        matches!(self, PyJson::Dict(_))
    }

    pub fn as_str(&self) -> Option<&str> {
        match self {
            PyJson::Str(s) => Some(s),
            _ => None,
        }
    }

    /// Python truthiness.
    pub fn truthy(&self) -> bool {
        match self {
            PyJson::Null => false,
            PyJson::Bool(b) => *b,
            PyJson::Int(digits) => digits.trim_start_matches('-').chars().any(|c| c != '0'),
            PyJson::Float(f) => *f != 0.0,
            PyJson::Str(s) => !s.is_empty(),
            PyJson::List(v) => !v.is_empty(),
            PyJson::Dict(d) => !d.is_empty(),
        }
    }

    /// `str(x)`.
    pub fn py_str(&self) -> String {
        match self {
            PyJson::Str(s) => s.clone(),
            other => other.py_repr(),
        }
    }

    /// `repr(x)`.
    pub fn py_repr(&self) -> String {
        match self {
            PyJson::Null => "None".into(),
            PyJson::Bool(true) => "True".into(),
            PyJson::Bool(false) => "False".into(),
            PyJson::Int(digits) => {
                if self.truthy() {
                    digits.clone()
                } else {
                    "0".into()
                }
            }
            PyJson::Float(f) => pytext::repr_float(*f),
            PyJson::Str(s) => pytext::repr_str(s),
            PyJson::List(v) => {
                let items: Vec<String> = v.iter().map(PyJson::py_repr).collect();
                format!("[{}]", items.join(", "))
            }
            PyJson::Dict(d) => {
                let items: Vec<String> = d
                    .iter()
                    .map(|(k, v)| format!("{}: {}", pytext::repr_str(k), v.py_repr()))
                    .collect();
                format!("{{{}}}", items.join(", "))
            }
        }
    }
}

/// A `json.JSONDecodeError`: its message, and the code-point offset it points at.
#[derive(Debug, Clone, PartialEq)]
pub struct DecodeError {
    pub msg: String,
    pub pos: usize,
    pub lineno: usize,
    pub colno: usize,
}

impl fmt::Display for DecodeError {
    /// `str(exc)`: `Expecting value: line 1 column 1 (char 0)`.
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "{}: line {} column {} (char {})",
            self.msg, self.lineno, self.colno, self.pos
        )
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum LoadError {
    /// What `json.loads` raises as `JSONDecodeError`.
    Decode(DecodeError),
    /// A document `json.loads` accepts and this port cannot represent.
    Unsupported(&'static str),
}

impl fmt::Display for LoadError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            LoadError::Decode(e) => e.fmt(f),
            LoadError::Unsupported(why) => write!(f, "unsupported JSON: {why}"),
        }
    }
}

struct Scanner<'a> {
    s: &'a [char],
    /// A `\uD800`-style escape was decoded to a lone surrogate, which a Rust string cannot
    /// hold; scanning goes on so that a later syntax error is still reported as Python does.
    lone_surrogate: std::cell::Cell<bool>,
}

fn decode_error(s: &[char], msg: &str, pos: usize) -> LoadError {
    let pos = pos.min(s.len());
    let lineno = s[..pos].iter().filter(|c| **c == '\n').count() + 1;
    let colno = match s[..pos].iter().rposition(|c| *c == '\n') {
        Some(nl) => pos - nl,
        None => pos + 1,
    };
    LoadError::Decode(DecodeError {
        msg: msg.to_string(),
        pos,
        lineno,
        colno,
    })
}

/// Python's `StopIteration(idx)`, which `raw_decode` turns into "Expecting value".
enum Fail {
    Stop(usize),
    Err(LoadError),
}

type Scan<T> = std::result::Result<T, Fail>;

fn is_ws(c: char) -> bool {
    matches!(c, ' ' | '\t' | '\n' | '\r')
}

impl Scanner<'_> {
    fn err(&self, msg: &str, pos: usize) -> Fail {
        Fail::Err(decode_error(self.s, msg, pos))
    }

    fn skip_ws(&self, mut idx: usize) -> usize {
        while idx < self.s.len() && is_ws(self.s[idx]) {
            idx += 1;
        }
        idx
    }

    fn at(&self, idx: usize) -> Option<char> {
        self.s.get(idx).copied()
    }

    fn starts_with(&self, idx: usize, word: &str) -> bool {
        let w: Vec<char> = word.chars().collect();
        self.s.len() >= idx + w.len() && self.s[idx..idx + w.len()] == w[..]
    }

    fn scan_once(&self, idx: usize, depth: usize) -> Scan<(PyJson, usize)> {
        let Some(c) = self.at(idx) else {
            return Err(Fail::Stop(idx));
        };
        if depth > 900 {
            return Err(Fail::Err(LoadError::Unsupported(
                "nesting deeper than 900 levels",
            )));
        }
        match c {
            '"' => {
                let (text, end) = self.scan_string(idx + 1)?;
                Ok((PyJson::Str(text), end))
            }
            '{' => self.parse_object(idx + 1, depth + 1),
            '[' => self.parse_array(idx + 1, depth + 1),
            'n' if self.starts_with(idx, "null") => Ok((PyJson::Null, idx + 4)),
            't' if self.starts_with(idx, "true") => Ok((PyJson::Bool(true), idx + 4)),
            'f' if self.starts_with(idx, "false") => Ok((PyJson::Bool(false), idx + 5)),
            'N' if self.starts_with(idx, "NaN") => Ok((PyJson::Float(f64::NAN), idx + 3)),
            'I' if self.starts_with(idx, "Infinity") => Ok((PyJson::Float(f64::INFINITY), idx + 8)),
            '-' if self.starts_with(idx, "-Infinity") => {
                Ok((PyJson::Float(f64::NEG_INFINITY), idx + 9))
            }
            _ => self.match_number(idx),
        }
    }

    fn digit_at(&self, idx: usize) -> bool {
        matches!(self.at(idx), Some('0'..='9'))
    }

    fn match_number(&self, start: usize) -> Scan<(PyJson, usize)> {
        let mut idx = start;
        let len = self.s.len();
        if self.at(idx) == Some('-') {
            idx += 1;
        }
        match self.at(idx) {
            Some('1'..='9') => {
                idx += 1;
                while self.digit_at(idx) {
                    idx += 1;
                }
            }
            Some('0') => idx += 1,
            _ => return Err(Fail::Stop(start)),
        }
        let mut is_float = false;
        if idx + 1 < len && self.at(idx) == Some('.') && self.digit_at(idx + 1) {
            is_float = true;
            idx += 2;
            while self.digit_at(idx) {
                idx += 1;
            }
        }
        if idx + 1 < len && matches!(self.at(idx), Some('e' | 'E')) {
            let e_start = idx;
            idx += 1;
            if idx + 1 < len && matches!(self.at(idx), Some('-' | '+')) {
                idx += 1;
            }
            while self.digit_at(idx) {
                idx += 1;
            }
            if self.digit_at(idx - 1) {
                is_float = true;
            } else {
                idx = e_start;
            }
        }
        let text: String = self.s[start..idx].iter().collect();
        if is_float {
            let f: f64 = text
                .parse()
                .map_err(|_| Fail::Err(LoadError::Unsupported("a float this port cannot parse")))?;
            Ok((PyJson::Float(f), idx))
        } else {
            Ok((PyJson::Int(text), idx))
        }
    }

    fn hex4(&self, from: usize) -> Option<u32> {
        let mut v = 0u32;
        for i in from..from + 4 {
            v = (v << 4) | self.at(i)?.to_digit(16)?;
        }
        Some(v)
    }

    /// `scanstring_unicode` with `strict=True`. `end` is the index after the opening quote.
    fn scan_string(&self, mut end: usize) -> Scan<(String, usize)> {
        let s = self.s;
        let len = s.len();
        let begin = end - 1;
        let mut out = String::new();
        loop {
            let mut next = end;
            let mut c = '\0';
            while next < len {
                c = s[next];
                if c == '"' || c == '\\' {
                    break;
                }
                if (c as u32) <= 0x1f {
                    return Err(self.err("Invalid control character at", next));
                }
                next += 1;
            }
            if !(next < len && (c == '"' || c == '\\')) {
                return Err(self.err("Unterminated string starting at", begin));
            }
            out.extend(&s[end..next]);
            next += 1;
            if c == '"' {
                return Ok((out, next));
            }
            if next == len {
                return Err(self.err("Unterminated string starting at", begin));
            }
            let esc = s[next];
            if esc != 'u' {
                end = next + 1;
                match esc {
                    '"' | '\\' | '/' => out.push(esc),
                    'b' => out.push('\u{8}'),
                    'f' => out.push('\u{c}'),
                    'n' => out.push('\n'),
                    'r' => out.push('\r'),
                    't' => out.push('\t'),
                    _ => return Err(self.err("Invalid \\escape", end - 2)),
                }
                continue;
            }
            next += 1;
            end = next + 4;
            if end >= len {
                return Err(self.err("Invalid \\uXXXX escape", next - 1));
            }
            let Some(mut code) = self.hex4(next) else {
                return Err(self.err("Invalid \\uXXXX escape", end - 5));
            };
            next = end;
            if (0xd800..0xdc00).contains(&code)
                && end + 6 < len
                && s[next] == '\\'
                && s[next + 1] == 'u'
            {
                next += 2;
                end += 6;
                let Some(low) = self.hex4(next) else {
                    return Err(self.err("Invalid \\uXXXX escape", end - 5));
                };
                if (0xdc00..0xe000).contains(&low) {
                    code = 0x10000 + ((code - 0xd800) << 10) + (low - 0xdc00);
                } else {
                    end -= 6;
                }
            }
            match char::from_u32(code) {
                Some(ch) => out.push(ch),
                None => {
                    self.lone_surrogate.set(true);
                    out.push('\u{fffd}');
                }
            }
        }
    }

    fn parse_object(&self, mut idx: usize, depth: usize) -> Scan<(PyJson, usize)> {
        let mut items: Vec<(String, PyJson)> = Vec::new();
        idx = self.skip_ws(idx);
        if self.at(idx) != Some('}') {
            loop {
                if self.at(idx) != Some('"') {
                    return Err(self.err("Expecting property name enclosed in double quotes", idx));
                }
                let (key, next) = self.scan_string(idx + 1)?;
                idx = self.skip_ws(next);
                if self.at(idx) != Some(':') {
                    return Err(self.err("Expecting ':' delimiter", idx));
                }
                idx = self.skip_ws(idx + 1);
                let (val, next) = self.scan_once(idx, depth)?;
                match items.iter_mut().find(|(k, _)| *k == key) {
                    Some(slot) => slot.1 = val,
                    None => items.push((key, val)),
                }
                idx = self.skip_ws(next);
                if self.at(idx) == Some('}') {
                    break;
                }
                if self.at(idx) != Some(',') {
                    return Err(self.err("Expecting ',' delimiter", idx));
                }
                idx = self.skip_ws(idx + 1);
            }
        }
        Ok((PyJson::Dict(items), idx + 1))
    }

    fn parse_array(&self, mut idx: usize, depth: usize) -> Scan<(PyJson, usize)> {
        let mut items = Vec::new();
        idx = self.skip_ws(idx);
        if self.at(idx) != Some(']') {
            loop {
                let (val, next) = self.scan_once(idx, depth)?;
                items.push(val);
                idx = self.skip_ws(next);
                if self.at(idx) == Some(']') {
                    break;
                }
                if self.at(idx) != Some(',') {
                    return Err(self.err("Expecting ',' delimiter", idx));
                }
                idx = self.skip_ws(idx + 1);
            }
        }
        Ok((PyJson::List(items), idx + 1))
    }
}

/// `json.loads(text)`.
pub fn loads(text: &str) -> Result<PyJson, LoadError> {
    let chars: Vec<char> = text.chars().collect();
    if chars.first() == Some(&'\u{feff}') {
        return Err(decode_error(
            &chars,
            "Unexpected UTF-8 BOM (decode using utf-8-sig)",
            0,
        ));
    }
    let sc = Scanner {
        s: &chars,
        lone_surrogate: std::cell::Cell::new(false),
    };
    let start = sc.skip_ws(0);
    let (value, end) = match sc.scan_once(start, 0) {
        Ok(v) => v,
        Err(Fail::Stop(at)) => return Err(decode_error(&chars, "Expecting value", at)),
        Err(Fail::Err(e)) => return Err(e),
    };
    let end = sc.skip_ws(end);
    if end != chars.len() {
        return Err(decode_error(&chars, "Extra data", end));
    }
    if sc.lone_surrogate.get() {
        return Err(LoadError::Unsupported("a lone surrogate escape"));
    }
    Ok(value)
}

/// A JSON string literal as `json.dumps` writes it with the default `ensure_ascii=True`:
/// everything outside printable ASCII becomes a lower-case `\uXXXX`, an astral character
/// a surrogate pair, and U+007F is escaped too.
pub fn dumps_str(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            ' '..='~' => out.push(c),
            c if (c as u32) < 0x10000 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => {
                let v = c as u32 - 0x10000;
                out.push_str(&format!(
                    "\\u{:04x}\\u{:04x}",
                    0xd800 + (v >> 10),
                    0xdc00 + (v & 0x3ff)
                ));
            }
        }
    }
    out.push('"');
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn msg(text: &str) -> String {
        loads(text).unwrap_err().to_string()
    }

    #[test]
    fn errors_carry_python_wording_and_position() {
        assert_eq!(msg(""), "Expecting value: line 1 column 1 (char 0)");
        assert_eq!(msg("{\"a\":}"), "Expecting value: line 1 column 6 (char 5)");
        assert_eq!(
            msg("[1 2]"),
            "Expecting ',' delimiter: line 1 column 4 (char 3)"
        );
        assert_eq!(msg("{} x"), "Extra data: line 1 column 4 (char 3)");
        assert_eq!(
            msg("{\n  a: 1}"),
            "Expecting property name enclosed in double quotes: line 2 column 3 (char 4)"
        );
        assert_eq!(
            msg("\"abc"),
            "Unterminated string starting at: line 1 column 1 (char 0)"
        );
        assert_eq!(
            msg("\"a\nb\""),
            "Invalid control character at: line 1 column 3 (char 2)"
        );
    }

    #[test]
    fn accepts_what_python_accepts() {
        assert_eq!(loads("NaN").map(|v| v.truthy()), Ok(true));
        assert_eq!(loads("-0").unwrap().py_repr(), "0");
        let d = loads(r#"{"a": 1, "b": 2, "a": 3}"#).unwrap();
        assert_eq!(d.py_repr(), "{'a': 3, 'b': 2}");
    }

    #[test]
    fn ensure_ascii_matches_python() {
        assert_eq!(
            dumps_str("a\u{7f}\u{e9}\u{1f600}"),
            "\"a\\u007f\\u00e9\\ud83d\\ude00\""
        );
    }
}
