//! `ds usage record`: one turn that reported its own token counts
//! (`core/telemetry/session_usage.py` behind `interfaces/cli/ds_usage.py`).
//!
//! The door validates the report, prices it from the published table, writes one
//! `token.consumed` event to the spool under the report token (so a retry is the same file) and
//! ingests the spool, then prints the stored summary with `json.dumps`.
//!
//! What this port declines, before writing anything (Python answers or fails there):
//! - a report token that is not a plain file name (`[A-Za-z0-9._-]`, not a Windows device
//!   name): Python writes `<spool>/spool/<token>.json`, so a token with a separator walks out
//!   of the spool;
//! - a count above `i64::MAX` (Python takes any integer; a count past 1e308 raises
//!   `OverflowError` from the cost sum);
//! - an authority that does not exist (Python's ingest decides what that means).

use std::sync::OnceLock;

use ds_authority::pytext;
use regex::Regex;
use serde_json::{json, Map, Value};

use crate::{DoorError, Env, Result};

const PROVIDER_MAX: usize = 64;
const MODEL_MAX: usize = 256;
const SESSION_MAX: usize = 128;
const TOKEN_MAX: usize = 80;

/// What `ds usage record` was asked to record.
pub struct UsageReport<'a> {
    pub provider: &'a str,
    pub model: &'a str,
    pub session_id: &'a str,
    pub report_token: &'a str,
    pub input_tokens: i64,
    pub output_tokens: i64,
    pub cache_creation_tokens: i64,
    pub cache_read_tokens: i64,
    pub project_id: Option<&'a str>,
}

/// How a door that prints a one-line summary ends.
#[derive(Debug, PartialEq)]
pub enum Outcome {
    /// Exit 0: the text printed on standard output (`json.dumps(summary)`).
    Recorded(String),
    /// Exit 2: the sentence printed on standard error (`UsageRejected` / `GateRejected`).
    Rejected(String),
}

/// `_plain`: strip, then 1 to `limit` characters with no control characters.
pub(crate) fn plain(value: &str, limit: usize, label: &str) -> std::result::Result<String, String> {
    let text = pytext::strip(value);
    if text.is_empty()
        || text.chars().count() > limit
        || text.chars().any(|c| (c as u32) < 32 || c as u32 == 127)
    {
        return Err(format!(
            "{label} must be 1 to {limit} characters with no control characters"
        ));
    }
    Ok(text.to_string())
}

/// The report token becomes a file name in the spool. Python joins it as it is; this port
/// carries only the names every platform agrees on and declines the rest.
pub(crate) fn declines_file_name(token: &str) -> Option<String> {
    let ok_chars = token
        .chars()
        .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'));
    // A device name opens the device on Windows whatever the extension: `NUL.json` is `NUL`.
    let stem = token.split('.').next().unwrap_or("").to_ascii_uppercase();
    let device = matches!(stem.as_str(), "CON" | "PRN" | "AUX" | "NUL")
        || (stem.len() == 4
            && (stem.starts_with("COM") || stem.starts_with("LPT"))
            && stem.as_bytes()[3].is_ascii_digit()
            && stem.as_bytes()[3] != b'0');
    if !ok_chars || device {
        return Some(format!(
            "report token {token:?} is not a plain file name; Python writes it as a path under the spool"
        ));
    }
    None
}

#[derive(Debug, Clone, Copy)]
struct Rates {
    input: f64,
    output: f64,
    cache_write: f64,
    cache_read: f64,
}

/// `CLAUDE_MODEL_PRICING`, from the copy `ds-analytics` generates from it (a test there fails
/// when it is stale).
fn rate(model: &str) -> Option<Rates> {
    static TABLE: OnceLock<Value> = OnceLock::new();
    let table = TABLE.get_or_init(|| {
        let ddl: Value =
            serde_json::from_str(include_str!("../../ds-analytics/analytics_ddl.json"))
                .expect("analytics_ddl.json is JSON");
        ddl["pricing"].clone()
    });
    let p = table.get(model)?;
    Some(Rates {
        input: p["input"].as_f64()?,
        output: p["output"].as_f64()?,
        cache_write: p["cache_write"].as_f64()?,
        cache_read: p["cache_read"].as_f64()?,
    })
}

/// `_normalize_model_id`: `re.sub(r"-\d{8}$", "", model.strip().lower())`.
fn normalize_model(model: &str) -> String {
    static DATE: OnceLock<Regex> = OnceLock::new();
    let re = DATE.get_or_init(|| Regex::new(r"-\d{8}$").expect("a valid pattern"));
    let lowered = pytext::strip(model).to_lowercase();
    re.replace(&lowered, "").into_owned()
}

/// `quote_cost`: the price in USD rounded to six places, or `None` for a model with no rate.
pub fn quote_cost(model: &str, counts: [i64; 4]) -> (Option<f64>, &'static str) {
    if model.is_empty() || model == "unspecified" || model == "unknown" {
        return (None, "unpriced");
    }
    let Some(r) = rate(&normalize_model(model)) else {
        return (None, "unpriced");
    };
    // The same left-to-right sum Python evaluates, integers widened to a double first.
    let cost = (counts[0] as f64 * r.input
        + counts[1] as f64 * r.output
        + counts[2] as f64 * r.cache_write
        + counts[3] as f64 * r.cache_read)
        / 1_000_000.0;
    (Some(round6(cost)), "priced")
}

/// `round(x, 6)`: correctly rounded from the exact binary value, ties to even, as both
/// CPython's `dtoa` and Rust's float formatting do.
pub fn round6(x: f64) -> f64 {
    format!("{x:.6}")
        .parse()
        .expect("a float prints as a float")
}

/// A float field as Python's `json.dumps` writes it, or `null`.
fn float_or_null(v: Option<f64>) -> Value {
    match v {
        Some(f) => Value::from(f),
        None => Value::Null,
    }
}

/// The envelope `CanonicalEventEnvelope(...).to_dict()` gives, keys in its order, with the event
/// id the report token and the timestamp now.
pub(crate) fn token_envelope(
    env: &Env,
    event_type: &str,
    token: &str,
    session_id: &str,
    project_id: Option<&str>,
    payload: Value,
    trace: Value,
) -> Value {
    let mut m = Map::new();
    m.insert("event_id".into(), json!(token));
    m.insert("event_type".into(), json!(event_type));
    m.insert("timestamp".into(), json!(env.now()));
    m.insert("schema_version".into(), json!(1));
    m.insert("session_id".into(), json!(session_id));
    m.insert("project_id".into(), json!(project_id));
    m.insert("severity".into(), json!("info"));
    m.insert("confidence".into(), json!("exact"));
    m.insert("trace".into(), trace);
    m.insert("payload".into(), payload);
    m.insert("source_type".into(), json!("confirmed"));
    m.insert("raw_prompt_retained".into(), json!(false));
    m.insert("raw_tool_output_retained".into(), json!(false));
    Value::Object(m)
}

/// Write the envelope to the spool and ingest it, as `write_envelopes` + `ingest_pending` do.
/// An ingest that fails leaves the file in `failed/` and the summary is still printed: Python
/// does not look at the ingest result either.
pub(crate) fn spool_and_ingest(env: &Env, envelope: &Value) -> Result<()> {
    ds_spool::write_event(envelope, &env.spool_root)
        .map_err(|e| DoorError::Runtime(format!("spool write failed: {e}")))?;
    let _ = ds_spool::ingest_pending(&env.spool_root, &env.db);
    Ok(())
}

/// `record_session_usage` and the printing around it in `cmd_usage_record`.
pub fn record(env: &Env, r: &UsageReport<'_>) -> Result<Outcome> {
    macro_rules! reject {
        ($e:expr) => {
            match $e {
                Ok(v) => v,
                Err(msg) => return Ok(Outcome::Rejected(msg)),
            }
        };
    }
    let provider = reject!(plain(r.provider, PROVIDER_MAX, "provider"));
    let model = reject!(plain(r.model, MODEL_MAX, "model"));
    let session_id = reject!(plain(r.session_id, SESSION_MAX, "session"));
    let token = reject!(plain(r.report_token, TOKEN_MAX, "report token"));
    let project_id = match r.project_id {
        Some(p) => Some(reject!(plain(p, SESSION_MAX, "project"))),
        None => None,
    };
    let count = |v: i64, label: &str| -> std::result::Result<i64, String> {
        if v < 0 {
            Err(format!("{label} must be a non-negative integer"))
        } else {
            Ok(v)
        }
    };
    let input = reject!(count(r.input_tokens, "input tokens"));
    let output = reject!(count(r.output_tokens, "output tokens"));
    let cache_write = reject!(count(r.cache_creation_tokens, "cache write tokens"));
    let cache_read = reject!(count(r.cache_read_tokens, "cache read tokens"));
    if input == 0 && output == 0 && cache_write == 0 && cache_read == 0 {
        return Ok(Outcome::Rejected(
            "a turn that reported no tokens is not recorded".into(),
        ));
    }
    if let Some(why) = declines_file_name(&token) {
        return Err(DoorError::Refused(why));
    }
    if !env.db.exists() {
        return Err(DoorError::Refused(
            "the authority does not exist; Python decides what ingesting into none means".into(),
        ));
    }

    let (cost_usd, cost_status) = quote_cost(&model, [input, output, cache_write, cache_read]);
    let payload = json!({
        "provider": provider,
        "model": model,
        "input_tokens": input,
        "output_tokens": output,
        "cache_creation_input_tokens": cache_write,
        "cache_read_input_tokens": cache_read,
        "granularity": "session_turn",
        "cost_usd": float_or_null(cost_usd),
        "cost_status": cost_status,
        "report_token": token,
    });
    let mut trace = Map::new();
    trace.insert("provider".into(), json!(provider));
    trace.insert("model_id".into(), json!(model));
    trace.insert("session_id".into(), json!(session_id));
    trace.insert(
        "attribution_status".into(),
        json!(if project_id.is_some() {
            "partial"
        } else {
            "orphan"
        }),
    );
    if let Some(p) = &project_id {
        trace.insert("project_id".into(), json!(p));
    }
    let envelope = token_envelope(
        env,
        "token.consumed",
        &token,
        &session_id,
        project_id.as_deref(),
        payload,
        Value::Object(trace),
    );
    spool_and_ingest(env, &envelope)?;

    let summary = json!({
        "event_id": token,
        "provider": provider,
        "model": model,
        "session_id": session_id,
        "project_id": project_id,
        "input_tokens": input,
        "output_tokens": output,
        "cost_usd": float_or_null(cost_usd),
        "cost_status": cost_status,
    });
    Ok(Outcome::Recorded(ds_events::pyjson::dumps(&summary)))
}
