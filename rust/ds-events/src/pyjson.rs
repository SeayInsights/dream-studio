//! `json.dumps(value)` as Python writes it: `", "` and `": "` separators, non-ASCII escaped
//! as `\uXXXX` (surrogate pairs above the BMP), keys in insertion order.
//!
//! The stored `trace` and `payload` columns are text, and a reader that compares them as
//! text (or hashes them) must see the same bytes whichever language wrote the row.
//!
//! Not matched: floats with an exponent. Python writes `1e+16`, serde writes `1e16`. No event
//! this repository emits carries such a number; it is listed in the README.

use std::io;

use serde::Serialize;
use serde_json::ser::Formatter;
use serde_json::Value;

struct PyFormatter {
    /// `ensure_ascii`: escape everything above U+007F.
    ascii: bool,
}

impl Formatter for PyFormatter {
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
        let mut buf = [0u16; 2];
        for ch in fragment.chars() {
            if ch.is_ascii() || !self.ascii {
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

fn render(value: &Value, ascii: bool) -> String {
    let mut out = Vec::new();
    let mut ser = serde_json::Serializer::with_formatter(&mut out, PyFormatter { ascii });
    value
        .serialize(&mut ser)
        .expect("a serde_json::Value always serialises");
    String::from_utf8(out).expect("the formatter writes valid UTF-8 only")
}

/// Serialise like Python's `json.dumps` with its defaults.
pub fn dumps(value: &Value) -> String {
    render(value, true)
}

/// Serialise like Python's `json.dumps(value, ensure_ascii=False)`: the same separators, with
/// non-ASCII text written as it is.
pub fn dumps_utf8(value: &Value) -> String {
    render(value, false)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn separators_and_key_order_follow_python() {
        let v: Value = serde_json::from_str(r#"{"b": [1, 2], "a": {"x": null}}"#).unwrap();
        assert_eq!(dumps(&v), r#"{"b": [1, 2], "a": {"x": null}}"#);
    }

    #[test]
    fn empty_containers_have_no_padding() {
        assert_eq!(dumps(&json!({})), "{}");
        assert_eq!(dumps(&json!([])), "[]");
    }

    #[test]
    fn non_ascii_is_escaped_with_surrogate_pairs() {
        // Python: json.dumps("caf\u00e9 \U0001f600") == '"caf\\u00e9 \\ud83d\\ude00"'
        assert_eq!(dumps(&json!("café 😀")), r#""caf\u00e9 \ud83d\ude00""#);
    }

    #[test]
    fn utf8_mode_keeps_non_ascii_text() {
        assert_eq!(dumps_utf8(&json!("café 😀")), "\"café 😀\"");
        assert_eq!(dumps_utf8(&json!({"k": "é"})), "{\"k\": \"é\"}");
    }

    #[test]
    fn control_characters_and_quotes_are_escaped() {
        assert_eq!(dumps(&json!("a\"b\\c\n\t\u{1}")), r#""a\"b\\c\n\t\u0001""#);
    }
}
