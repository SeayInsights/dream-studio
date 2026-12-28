//! `json.dumps(value)` as Python writes it: `", "` and `": "` separators, non-ASCII escaped
//! as `\uXXXX` (surrogate pairs above the BMP), keys in insertion order.
//!
//! The stored `trace` and `payload` columns are text, and a reader that compares them as
//! text (or hashes them) must see the same bytes whichever language wrote the row.
//!
//! Floats are written as Python's `repr` writes them (`1e-05`, `1e+16`; see `float_repr`),
//! where serde_json writes `1e-5` and `1e16`.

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

    /// Python's `repr(float)`, which `json.dumps` writes for a float: `1e-05` where serde's
    /// shortest form says `1e-5`, `1e+16` where it says `1e16`.
    fn write_f64<W: ?Sized + io::Write>(&mut self, w: &mut W, value: f64) -> io::Result<()> {
        w.write_all(float_repr(value).as_bytes())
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

/// `repr(float)` for a finite `f`: the shortest digits that round-trip (what Rust's `{:e}`
/// prints too), laid out as CPython's `float_repr_style = 'short'` does: positional notation
/// when the decimal exponent is in `-4..16`, otherwise `d.ddde+XX` with at least two exponent
/// digits, and `.0` on a whole number.
pub fn float_repr(f: f64) -> String {
    if f == 0.0 {
        return if f.is_sign_negative() { "-0.0" } else { "0.0" }.to_string();
    }
    let sci = format!("{f:e}");
    let (mantissa, exp) = sci
        .split_once('e')
        .expect("LowerExp always has an exponent");
    let exp: i32 = exp.parse().expect("a decimal exponent");
    let (sign, mantissa) = match mantissa.strip_prefix('-') {
        Some(rest) => ("-", rest),
        None => ("", mantissa),
    };
    let digits: String = mantissa.chars().filter(|c| *c != '.').collect();
    let n = digits.len() as i32;
    // value = 0.DIGITS * 10^decpt
    let decpt = exp + 1;
    let body = if !(-3..=16).contains(&decpt) {
        let tail = if n > 1 {
            format!(".{}", &digits[1..])
        } else {
            String::new()
        };
        let sign_e = if exp < 0 { '-' } else { '+' };
        format!("{}{}e{}{:02}", &digits[..1], tail, sign_e, exp.abs())
    } else if decpt <= 0 {
        format!("0.{}{}", "0".repeat((-decpt) as usize), digits)
    } else if decpt >= n {
        format!("{}{}.0", digits, "0".repeat((decpt - n) as usize))
    } else {
        format!(
            "{}.{}",
            &digits[..decpt as usize],
            &digits[decpt as usize..]
        )
    };
    format!("{sign}{body}")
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
    fn floats_are_written_as_python_reprs() {
        // Each expected text is `json.dumps(x)` in CPython 3.12.
        let cases: &[(f64, &str)] = &[
            (0.0, "0.0"),
            (-0.0, "-0.0"),
            (1.0, "1.0"),
            (0.1, "0.1"),
            (100.0, "100.0"),
            (0.0001, "0.0001"),
            (0.00009999, "9.999e-05"),
            (0.00003, "3e-05"),
            (0.000001, "1e-06"),
            (1.5e-7, "1.5e-07"),
            (0.007812, "0.007812"),
            (123456789012345.0, "123456789012345.0"),
            (1234567890123456.0, "1234567890123456.0"),
            (1e15, "1000000000000000.0"),
            (1e16, "1e+16"),
            (1.5e16, "1.5e+16"),
            (1.2345678901234568e17, "1.2345678901234568e+17"),
            (1e22, "1e+22"),
            (1e100, "1e+100"),
            (1e-100, "1e-100"),
            (-2.5e-5, "-2.5e-05"),
            (-12.75, "-12.75"),
            (5e-324, "5e-324"),
            (1.7976931348623157e308, "1.7976931348623157e+308"),
        ];
        for (f, want) in cases {
            assert_eq!(float_repr(*f), *want, "repr of {f:?}");
            assert_eq!(dumps(&json!({ "x": *f })), format!("{{\"x\": {want}}}"));
        }
        // A whole number held as an integer stays an integer.
        assert_eq!(dumps(&json!({"x": 3})), r#"{"x": 3}"#);
    }

    #[test]
    fn control_characters_and_quotes_are_escaped() {
        assert_eq!(dumps(&json!("a\"b\\c\n\t\u{1}")), r#""a\"b\\c\n\t\u0001""#);
    }
}
