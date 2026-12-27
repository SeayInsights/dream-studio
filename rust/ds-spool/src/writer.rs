//! `spool.writer.write_event`: one envelope becomes one file, written atomically.

use std::collections::BTreeMap;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

use ds_events::pyjson::dumps_utf8;
use ds_events::validator::py_repr;
use serde_json::Value;

use crate::error::{Result, SpoolError};
use crate::layout::{ensure_dirs, state_dir, SpoolState};

/// `event type -> payload keys it requires`, generated from the Python registry by
/// `tools/gen_required_keys.py`; a parity test fails when it is stale.
const REQUIRED_KEYS_JSON: &str = include_str!("../required_keys.json");

pub fn required_keys() -> &'static BTreeMap<String, Vec<String>> {
    static TABLE: OnceLock<BTreeMap<String, Vec<String>>> = OnceLock::new();
    TABLE.get_or_init(|| {
        serde_json::from_str(REQUIRED_KEYS_JSON).expect("required_keys.json is valid JSON")
    })
}

/// Python's `str()` of the scalars an `event_id` or `event_type` can be.
fn py_text(field: &'static str, v: &Value) -> Result<String> {
    match v {
        Value::String(s) => Ok(s.clone()),
        Value::Null => Ok("None".into()),
        Value::Bool(true) => Ok("True".into()),
        Value::Bool(false) => Ok("False".into()),
        Value::Number(n) if n.is_i64() || n.is_u64() => Ok(n.to_string()),
        _ => Err(SpoolError::Unspellable(field)),
    }
}

/// `_validate_payload_keys`: a required payload key that is absent is an error. Anything that
/// is not a registered event type with a dict payload passes, as in Python, where every
/// other failure is swallowed.
pub fn validate_payload_keys(envelope: &Value) -> Result<()> {
    let Some(Value::String(event_type)) = envelope.get("event_type") else {
        return Ok(());
    };
    let Some(required) = required_keys().get(event_type) else {
        return Ok(());
    };
    let payload = match envelope.get("payload") {
        Some(v) if is_truthy(v) => v,
        _ => &Value::Object(Default::default()),
    };
    let Value::Object(p) = payload else {
        return Ok(());
    };
    // `sorted(missing)`: the required list is already sorted.
    let missing: Vec<&String> = required.iter().filter(|k| !p.contains_key(*k)).collect();
    if missing.is_empty() {
        return Ok(());
    }
    let listed: Vec<String> = missing.iter().map(|k| py_repr(k)).collect();
    Err(SpoolError::MissingPayloadKeys {
        event_type: event_type.clone(),
        missing: format!("[{}]", listed.join(", ")),
    })
}

fn is_truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// Write the envelope to `<root>/spool/<event_id>.json` through a temporary file in the same
/// directory and a rename, so a reader never sees half a file. A missing `schema_version`
/// becomes 1 and a missing `event_id` a fresh UUID, both appended after the existing keys.
pub fn write_event(envelope: &Value, root: &Path) -> Result<PathBuf> {
    validate_payload_keys(envelope)?;
    let mut env = envelope.clone();
    if let Value::Object(m) = &mut env {
        if !m.contains_key("schema_version") {
            m.insert("schema_version".into(), Value::from(1));
        }
        if !m.contains_key("event_id") {
            m.insert(
                "event_id".into(),
                Value::String(uuid::Uuid::new_v4().to_string()),
            );
        }
    }
    ensure_dirs(root)?;
    let dest_dir = state_dir(SpoolState::Spool, root);
    let id = match env.get("event_id") {
        Some(v) => py_text("event_id", v)?,
        None => "unknown".to_string(),
    };
    let dest = dest_dir.join(format!("{id}.json"));

    let mut tmp = tempfile::Builder::new()
        .suffix(".tmp")
        .tempfile_in(&dest_dir)?;
    tmp.write_all(dumps_utf8(&env).as_bytes())?;
    tmp.as_file().sync_all().ok();
    tmp.persist(&dest).map_err(|e| e.error)?;
    Ok(dest)
}
