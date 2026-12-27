//! The event validation gate: a port of `core/validation/event_validator.py`.
//!
//! `Validator::validate` returns the same verdict and the same error list as
//! `EventValidator.validate`, in the same order, with these differences (the parity test
//! compares verdict and messages and holds everything else equal):
//!
//! * The text of a JSON Schema failure is the Rust `jsonschema` crate's, not Python's. The
//!   verdict agrees; the sentence after `Schema validation failed:` does not.
//! * `datetime.fromisoformat` is ported for calendar dates (`YYYY-MM-DD`, `YYYYMMDD`) with
//!   any ASCII separator and the CPython 3.11+ time and offset grammar. ISO week dates
//!   (`2026-W05-1`) and a non-ASCII separator are rejected here and accepted by Python, so
//!   the Rust gate is the stricter one on those.
//! * `int(hex, 16)` inside `uuid.UUID` accepts any Unicode decimal digit; only ASCII is
//!   accepted here.
//! * Where Python would raise (a non-string `event_id` or `timestamp`, an unhashable or
//!   non-string `event_type`) this returns `Err`.

use std::collections::BTreeSet;
use std::path::Path;

use serde_json::Value;

use crate::error::{EventsError, Result};

const SEVERITIES: [&str; 5] = ["info", "low", "medium", "high", "critical"];

/// `ValidationResult`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Verdict {
    pub is_valid: bool,
    pub errors: Vec<String>,
}

pub struct Validator {
    allowed: BTreeSet<String>,
    domains: serde_json::Map<String, Value>,
    /// The compiled schema, or the reason it would not compile.
    schema: std::result::Result<jsonschema::Validator, String>,
}

impl Validator {
    /// `EventValidator(taxonomy_path, schema_path)`.
    pub fn load(taxonomy_path: &Path, schema_path: &Path) -> Result<Self> {
        let taxonomy: Value = serde_json::from_slice(&std::fs::read(taxonomy_path)?)?;
        let schema: Value = serde_json::from_slice(&std::fs::read(schema_path)?)?;
        Ok(Self::new(&taxonomy, &schema))
    }

    pub fn new(taxonomy: &Value, schema: &Value) -> Self {
        let domains = taxonomy
            .get("allowed_event_types")
            .and_then(Value::as_object)
            .cloned()
            .unwrap_or_default();
        let allowed = domains
            .values()
            .filter_map(Value::as_array)
            .flatten()
            .filter_map(Value::as_str)
            .map(str::to_string)
            .collect();
        // Python's `jsonschema.validate` is given no format checker, so `format` is an
        // annotation there and must not be an assertion here; the draft is the schema's own.
        let schema = jsonschema::options()
            .with_draft(jsonschema::Draft::Draft7)
            .should_validate_formats(false)
            .build(schema)
            .map_err(|e| e.to_string());
        Self {
            allowed,
            domains,
            schema,
        }
    }

    pub fn allowed_event_types(&self) -> Vec<&str> {
        self.allowed.iter().map(String::as_str).collect()
    }

    /// `get_event_types_for_domain`.
    pub fn event_types_for_domain(&self, domain: &str) -> Vec<&str> {
        self.domains
            .get(domain)
            .and_then(Value::as_array)
            .map(|a| a.iter().filter_map(Value::as_str).collect())
            .unwrap_or_default()
    }

    /// `EventValidator.validate`.
    pub fn validate(&self, event: &Value) -> Result<Verdict> {
        let mut errors = Vec::new();

        // 1. event_type against the registry.
        let event_type = event.get("event_type");
        let et_text = match event_type {
            Some(v) if truthy(v) => Some(text_of("event_type", v)?),
            _ => None,
        };
        match &et_text {
            None => errors.push("Missing required field: event_type".to_string()),
            Some(t) if !matches!(event_type, Some(Value::String(_))) => {
                // Python looks a non-string up in a set of strings: not a member.
                errors.push(unknown_type(t, &self.allowed));
            }
            Some(t) if !self.allowed.contains(t.as_str()) => {
                errors.push(unknown_type(t, &self.allowed));
            }
            Some(_) => {}
        }

        // 2. JSON Schema.
        match &self.schema {
            Err(why) => errors.push(format!("Invalid JSON Schema: {why}")),
            Ok(compiled) => {
                // Python's `re` lets `$` match before one final newline and the Rust regex
                // crate does not; the schema's only `pattern` is anchored with `$`, so it is
                // evaluated on the text without that newline.
                let mut seen = event.clone();
                if let Some(Value::String(t)) = seen.get_mut("event_type") {
                    if t.ends_with('\n') {
                        t.pop();
                    }
                }
                let first = compiled.iter_errors(&seen).next().map(|e| e.to_string());
                if let Some(first) = first {
                    errors.push(format!("Schema validation failed: {first}"));
                }
            }
        }

        // 3. event_type format.
        if let Some(t) = &et_text {
            if !matches!(event_type, Some(Value::String(_))) {
                return Err(EventsError::Unvalidatable("event_type is not a string"));
            }
            if !matches_event_type_pattern(t) {
                errors.push(format!(
                    "Invalid event_type format: '{t}'. Must match pattern: \
                     domain.entity.action (lowercase, underscores allowed)"
                ));
            }
        }

        // 4. Trace completeness.
        match event.get("trace") {
            None => errors.push(trace_empty()),
            Some(Value::Object(o)) => {
                if !o.values().any(truthy) {
                    errors.push(trace_empty());
                }
            }
            Some(_) => errors.push("Trace must be an object".to_string()),
        }

        // 5. event_id is a UUID.
        if let Some(v) = event.get("event_id").filter(|v| truthy(v)) {
            let Value::String(s) = v else {
                return Err(EventsError::Unvalidatable("event_id is not a string"));
            };
            if !uuid_ok(s) {
                errors.push(format!("Invalid event_id: '{s}'. Must be a valid UUID"));
            }
        }

        // 6. timestamp is ISO-8601.
        if let Some(v) = event.get("timestamp").filter(|v| truthy(v)) {
            let Value::String(s) = v else {
                return Err(EventsError::Unvalidatable("timestamp is not a string"));
            };
            if !fromisoformat_ok(&s.replace('Z', "+00:00")) {
                errors.push(format!("Invalid timestamp: '{s}'. Must be ISO-8601 format"));
            }
        }

        // 7. severity.
        if let Some(v) = event.get("severity").filter(|v| truthy(v)) {
            let shown = text_of("severity", v)?;
            let ok = matches!(v, Value::String(s) if SEVERITIES.contains(&s.as_str()));
            if !ok {
                errors.push(format!(
                    "Invalid severity: '{shown}'. Must be one of: info, low, medium, high, critical"
                ));
            }
        }

        Ok(Verdict {
            is_valid: errors.is_empty(),
            errors,
        })
    }
}

fn trace_empty() -> String {
    "Trace must contain at least one ID \
     (project_id, prd_id, task_id, agent_id, workflow_id, execution_id)"
        .to_string()
}

fn unknown_type(t: &str, allowed: &BTreeSet<String>) -> String {
    let listed: Vec<String> = allowed.iter().map(|s| py_repr(s)).collect();
    format!(
        "Unknown event_type: '{t}'. Not in taxonomy. Valid types: [{}]",
        listed.join(", ")
    )
}

/// Python truthiness of a JSON value.
fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// `str(value)` for the scalars whose Python text is unambiguous.
fn text_of(field: &'static str, v: &Value) -> Result<String> {
    match v {
        Value::String(s) => Ok(s.clone()),
        Value::Bool(true) => Ok("True".into()),
        Value::Bool(false) => Ok("False".into()),
        Value::Number(n) if n.is_i64() || n.is_u64() => Ok(n.to_string()),
        _ => Err(EventsError::Unvalidatable(match field {
            "event_type" => "event_type has no Python-identical text form",
            _ => "severity has no Python-identical text form",
        })),
    }
}

/// `repr()` of an ASCII-printable string, which is all a taxonomy holds.
pub fn py_repr(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::from(quote);
    for c in s.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

/// `^[a-z]+\.[a-z_]+\.[a-z_]+$` with Python's `$`, which also matches before one final `\n`.
pub fn matches_event_type_pattern(s: &str) -> bool {
    let s = s.strip_suffix('\n').unwrap_or(s);
    let parts: Vec<&str> = s.split('.').collect();
    parts.len() == 3
        && !parts[0].is_empty()
        && parts[0].bytes().all(|b| b.is_ascii_lowercase())
        && parts[1..]
            .iter()
            .all(|p| !p.is_empty() && p.bytes().all(|b| b.is_ascii_lowercase() || b == b'_'))
}

/// `uuid.UUID(s)` succeeding: drop `urn:` and `uuid:`, strip braces, drop hyphens, then 32
/// characters that `int(x, 16)` reads (hyphens are gone, so no sign but `+`).
pub fn uuid_ok(s: &str) -> bool {
    let h = s.replace("urn:", "").replace("uuid:", "");
    let h = h.trim_matches(|c| c == '{' || c == '}').replace('-', "");
    h.chars().count() == 32 && int16_ok(&h)
}

/// `int(s, 16)` succeeding, ASCII only: surrounding whitespace, an optional sign, an optional
/// `0x`, hex digits with single underscores between them.
fn int16_ok(s: &str) -> bool {
    let t = s.trim_matches(|c: char| c.is_ascii_whitespace() || c == '\x0b');
    let t = t.strip_prefix(['+', '-']).unwrap_or(t);
    let t = t
        .strip_prefix("0x")
        .or_else(|| t.strip_prefix("0X"))
        .map(|rest| rest.strip_prefix('_').unwrap_or(rest))
        .unwrap_or(t);
    if t.is_empty() || t.starts_with('_') || t.ends_with('_') || t.contains("__") {
        return false;
    }
    t.bytes().all(|b| b.is_ascii_hexdigit() || b == b'_')
}

// ---- datetime.fromisoformat (CPython 3.11+), calendar dates only -----------------------

struct Text<'a>(&'a [u8]);

impl Text<'_> {
    /// The byte at `i`, or NUL past the end, as the C parser reads its NUL-terminated string.
    fn at(&self, i: usize) -> u8 {
        self.0.get(i).copied().unwrap_or(0)
    }
    fn digits(&self, i: usize, n: usize) -> Option<u32> {
        let mut v = 0u32;
        for k in 0..n {
            let c = self.at(i + k);
            if !c.is_ascii_digit() {
                return None;
            }
            v = v * 10 + u32::from(c - b'0');
        }
        Some(v)
    }
}

fn is_leap(y: u32) -> bool {
    y.is_multiple_of(4) && (!y.is_multiple_of(100) || y.is_multiple_of(400))
}

fn days_in_month(y: u32, m: u32) -> u32 {
    match m {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        _ if is_leap(y) => 29,
        _ => 28,
    }
}

/// `parse_hh_mm_ss_ff`: `Some(1)` when characters remain after the time, `Some(0)` when it
/// ended exactly at `end`, `None` when malformed. Returns the three fields.
fn parse_hhmmssff(t: &Text, start: usize, end: usize) -> Option<(u32, [u32; 3])> {
    let mut p = start;
    let mut vals = [0u32; 3];
    let mut has_sep = true;
    for i in 0..3 {
        vals[i] = t.digits(p, 2)?;
        p += 2;
        let c = t.at(p);
        p += 1;
        if i == 0 {
            has_sep = c == b':';
        }
        if p >= end {
            return Some((u32::from(c != 0), vals));
        } else if has_sep && c == b':' {
            continue;
        } else if c == b'.' || c == b',' {
            break;
        } else if !has_sep {
            p -= 1;
        } else {
            return None;
        }
    }
    // Reaching here means `p < end` (the loop returns first otherwise), so at least one
    // fractional digit is required; the C source would read before an array for none.
    let to_parse = (end - p).min(6);
    t.digits(p, to_parse)?;
    p += to_parse;
    while t.at(p).is_ascii_digit() {
        p += 1;
    }
    Some((u32::from(t.at(p) != 0), vals))
}

/// `datetime.fromisoformat(s)` succeeding, for calendar dates.
pub fn fromisoformat_ok(s: &str) -> bool {
    if !s.is_ascii() {
        return false;
    }
    let t = Text(s.as_bytes());
    let len = s.len();
    let (sep, extended) = match t.at(4) {
        b'-' => {
            if t.at(5) == b'W' {
                return false;
            }
            (10, true)
        }
        b'W' => return false,
        _ => (8, false),
    };
    // The date: YYYY-MM-DD or YYYYMMDD.
    let Some(year) = t.digits(0, 4) else {
        return false;
    };
    let mut p = 4;
    if extended {
        p += 1;
    }
    let Some(month) = t.digits(p, 2) else {
        return false;
    };
    p += 2;
    if extended {
        if t.at(p) != b'-' {
            return false;
        }
        p += 1;
    }
    let Some(day) = t.digits(p, 2) else {
        return false;
    };
    if !(1..=9999).contains(&year)
        || !(1..=12).contains(&month)
        || !(1..=days_in_month(year, month)).contains(&day)
    {
        return false;
    }
    if len <= sep {
        return len == sep;
    }
    // The time, after one separator character.
    let tstart = sep + 1;
    if tstart >= len {
        return false;
    }
    let tz_pos = (tstart..len).find(|&i| matches!(t.at(i), b'Z' | b'+' | b'-'));
    let time_end = tz_pos.unwrap_or(len);
    let Some((rc, [h, m, sec])) = parse_hhmmssff(&t, tstart, time_end) else {
        return false;
    };
    if h > 23 || m > 59 || sec > 59 {
        return false;
    }
    let Some(tz) = tz_pos else {
        return rc == 0;
    };
    match parse_hhmmssff(&t, tz + 1, len) {
        Some((0, [th, tm, ts])) => {
            // A timezone offset must lie strictly inside one day.
            u64::from(th) * 3600 + u64::from(tm) * 60 + u64::from(ts) < 86_400
        }
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn event_type_pattern_follows_python_dollar() {
        assert!(matches_event_type_pattern("a.b.c"));
        assert!(matches_event_type_pattern("a.b_c.d_e\n"));
        assert!(!matches_event_type_pattern("a.b.c\n\n"));
        assert!(!matches_event_type_pattern("A.b.c"));
        assert!(!matches_event_type_pattern("a.b"));
        assert!(!matches_event_type_pattern("a..c"));
        assert!(!matches_event_type_pattern("a.b.c.d"));
    }

    #[test]
    fn uuid_shapes() {
        assert!(uuid_ok("123e4567-e89b-12d3-a456-426614174000"));
        assert!(uuid_ok("{123e4567-e89b-12d3-a456-426614174000}"));
        assert!(uuid_ok("urn:uuid:123e4567-e89b-12d3-a456-426614174000"));
        assert!(uuid_ok("123e4567e89b12d3a456426614174000"));
        assert!(!uuid_ok("123e4567-e89b-12d3-a456-42661417400"));
        assert!(!uuid_ok("not-a-uuid"));
    }

    #[test]
    fn iso_week_dates_are_rejected_where_python_accepts_them() {
        assert!(!fromisoformat_ok("2026-W05-1"));
        assert!(fromisoformat_ok("2026-02-01T10:00:00+00:00"));
    }
}
