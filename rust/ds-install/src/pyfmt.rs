//! `json.dumps(value, indent=2, sort_keys=True)` as `interfaces/cli/cli_utils._print` writes it,
//! and the `ensure_ascii` default: two-space indent, a comma and a newline between items, `": "`
//! after a key, keys sorted (at every depth), non-ASCII written as `\uXXXX` (surrogate pairs above
//! the BMP), empty containers as `{}` and `[]`.

use std::io;

use serde::Serialize;
use serde_json::ser::{Formatter, PrettyFormatter};
use serde_json::{Map, Value};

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
        begin_object_value,
        end_array_value,
        end_object_value
    );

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

/// The value with every object's keys in code-point order, as `sort_keys=True` writes them.
fn sorted(value: &Value) -> Value {
    match value {
        Value::Object(map) => {
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort();
            let mut out = Map::new();
            for key in keys {
                out.insert(key.clone(), sorted(&map[key]));
            }
            Value::Object(out)
        }
        Value::Array(items) => Value::Array(items.iter().map(sorted).collect()),
        other => other.clone(),
    }
}

/// `json.dumps(value, indent=2, sort_keys=True)` (no trailing newline).
pub fn dumps_sorted(value: &Value) -> String {
    dumps_with(&sorted(value))
}

/// `json.dumps(value, indent=2)`: keys in the order the value holds them (no trailing newline).
pub fn dumps_ordered(value: &Value) -> String {
    dumps_with(value)
}

fn dumps_with(value: &Value) -> String {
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
    fn keys_are_sorted_at_every_depth_and_non_ascii_is_escaped() {
        let v =
            json!({"b": {"z": 1, "a": [true, null]}, "a": "caf\u{e9} \u{1f600}", "e": {}, "l": []});
        assert_eq!(
            dumps_sorted(&v),
            "{\n  \"a\": \"caf\\u00e9 \\ud83d\\ude00\",\n  \"b\": {\n    \"a\": [\n      true,\n      null\n    ],\n    \"z\": 1\n  },\n  \"e\": {},\n  \"l\": []\n}"
        );
    }
}
