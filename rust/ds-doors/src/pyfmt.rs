//! `json.dumps(value, indent=2)` as Python writes it: two-space indent, `", "`-less item
//! separators (a comma and a newline), `": "` after a key, non-ASCII escaped as `\uXXXX`
//! (surrogate pairs above the BMP), keys in insertion order, empty containers as `{}`/`[]`.

use std::io;

use serde::Serialize;
use serde_json::ser::{Formatter, PrettyFormatter};
use serde_json::Value;

struct Indent2<'a> {
    inner: PrettyFormatter<'a>,
}

macro_rules! forward {
    ($($name:ident),*) => {
        $(fn $name<W: ?Sized + io::Write>(&mut self, w: &mut W) -> io::Result<()> {
            self.inner.$name(w)
        })*
    };
}

impl Formatter for Indent2<'_> {
    forward!(
        begin_array,
        end_array,
        begin_object,
        end_object,
        begin_object_value
    );

    fn end_array_value<W: ?Sized + io::Write>(&mut self, w: &mut W) -> io::Result<()> {
        self.inner.end_array_value(w)
    }
    fn end_object_value<W: ?Sized + io::Write>(&mut self, w: &mut W) -> io::Result<()> {
        self.inner.end_object_value(w)
    }
    fn begin_array_value<W: ?Sized + io::Write>(
        &mut self,
        w: &mut W,
        first: bool,
    ) -> io::Result<()> {
        self.inner.begin_array_value(w, first)
    }
    fn begin_object_key<W: ?Sized + io::Write>(
        &mut self,
        w: &mut W,
        first: bool,
    ) -> io::Result<()> {
        self.inner.begin_object_key(w, first)
    }

    fn write_string_fragment<W: ?Sized + io::Write>(
        &mut self,
        w: &mut W,
        fragment: &str,
    ) -> io::Result<()> {
        let mut buf = [0u16; 2];
        for ch in fragment.chars() {
            if ch.is_ascii() {
                let mut b = [0u8; 4];
                w.write_all(ch.encode_utf8(&mut b).as_bytes())?;
            } else {
                for unit in ch.encode_utf16(&mut buf) {
                    write!(w, "\\u{:04x}", unit)?;
                }
            }
        }
        Ok(())
    }
}

/// `json.dumps(value)`: the default separators (`", "` between items, `": "` after a key) on
/// one line, non-ASCII escaped as `\uXXXX`, keys in insertion order.
struct Compact;

impl Formatter for Compact {
    fn begin_array_value<W: ?Sized + io::Write>(
        &mut self,
        w: &mut W,
        first: bool,
    ) -> io::Result<()> {
        if first {
            Ok(())
        } else {
            w.write_all(b", ")
        }
    }
    fn begin_object_key<W: ?Sized + io::Write>(
        &mut self,
        w: &mut W,
        first: bool,
    ) -> io::Result<()> {
        if first {
            Ok(())
        } else {
            w.write_all(b", ")
        }
    }
    fn begin_object_value<W: ?Sized + io::Write>(&mut self, w: &mut W) -> io::Result<()> {
        w.write_all(b": ")
    }

    fn write_string_fragment<W: ?Sized + io::Write>(
        &mut self,
        w: &mut W,
        fragment: &str,
    ) -> io::Result<()> {
        write_ascii_fragment(w, fragment)
    }
}

fn write_ascii_fragment<W: ?Sized + io::Write>(w: &mut W, fragment: &str) -> io::Result<()> {
    let mut buf = [0u16; 2];
    for ch in fragment.chars() {
        if ch.is_ascii() {
            let mut b = [0u8; 4];
            w.write_all(ch.encode_utf8(&mut b).as_bytes())?;
        } else {
            for unit in ch.encode_utf16(&mut buf) {
                write!(w, "\\u{:04x}", unit)?;
            }
        }
    }
    Ok(())
}

/// `json.dumps(value)`: what a door that prints without `indent=2` writes.
pub fn dumps_compact(value: &Value) -> String {
    let mut out = Vec::new();
    let mut ser = serde_json::Serializer::with_formatter(&mut out, Compact);
    value
        .serialize(&mut ser)
        .expect("a serde_json::Value always serialises");
    String::from_utf8(out).expect("the formatter writes valid UTF-8 only")
}

pub fn dumps_indent2(value: &Value) -> String {
    let mut out = Vec::new();
    let mut ser = serde_json::Serializer::with_formatter(
        &mut out,
        Indent2 {
            inner: PrettyFormatter::with_indent(b"  "),
        },
    );
    value
        .serialize(&mut ser)
        .expect("a serde_json::Value always serialises");
    String::from_utf8(out).expect("the formatter writes valid UTF-8 only")
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn matches_python_default_separators() {
        let v = json!({"ok": false, "a": [1, {"b": null}], "e": {}, "l": [], "s": "caf\u{e9} \u{1f600}"});
        assert_eq!(
            dumps_compact(&v),
            "{\"ok\": false, \"a\": [1, {\"b\": null}], \"e\": {}, \"l\": [], \
             \"s\": \"caf\\u00e9 \\ud83d\\ude00\"}"
        );
    }

    #[test]
    fn matches_python_indent_two() {
        let v = json!({"ok": true, "a": [1, {"b": null}], "e": {}, "l": [], "s": "caf\u{e9}"});
        assert_eq!(
            dumps_indent2(&v),
            "{\n  \"ok\": true,\n  \"a\": [\n    1,\n    {\n      \"b\": null\n    }\n  ],\n  \
             \"e\": {},\n  \"l\": [],\n  \"s\": \"caf\\u00e9\"\n}"
        );
    }
}
