//! A canonical-table row as the event dict a projection handler receives
//! (`_row_to_event` and `_parse_json` in `framework_events.py`).

use rusqlite::types::ValueRef;
use rusqlite::Row;
use serde_json::{json, Map, Value};

/// `_parse_json`: a string is parsed (a bad one is `{}`); anything else is itself unless falsy.
fn parse_json(v: ValueRef<'_>) -> Value {
    match v {
        ValueRef::Text(t) => std::str::from_utf8(t)
            .ok()
            .and_then(|s| serde_json::from_str(s).ok())
            .unwrap_or_else(|| json!({})),
        ValueRef::Integer(n) if n != 0 => json!(n),
        ValueRef::Real(f) if f != 0.0 => json!(f),
        _ => json!({}),
    }
}

fn plain(v: ValueRef<'_>) -> Value {
    match v {
        ValueRef::Null => Value::Null,
        ValueRef::Integer(n) => json!(n),
        ValueRef::Real(f) => json!(f),
        ValueRef::Text(t) => Value::String(String::from_utf8_lossy(t).into_owned()),
        ValueRef::Blob(_) => Value::Null,
    }
}

const BUSINESS_CONTEXT: [&str; 4] = ["project_id", "milestone_id", "work_order_id", "task_id"];
const AI_CONTEXT: [&str; 6] = [
    "session_id",
    "skill_id",
    "workflow_id",
    "agent_id",
    "hook_id",
    "model_id",
];

pub fn row_to_event(row: &Row<'_>, source: &str) -> rusqlite::Result<Value> {
    let names: Vec<String> = row
        .as_ref()
        .column_names()
        .iter()
        .map(|s| s.to_string())
        .collect();
    let col = |name: &str| names.iter().position(|n| n == name);
    let get = |name: &str| -> rusqlite::Result<Option<ValueRef<'_>>> {
        col(name).map(|i| row.get_ref(i)).transpose()
    };
    let mut event = Map::new();
    for key in ["event_id", "event_type", "event_timestamp"] {
        event.insert(key.into(), plain(get(key)?.unwrap_or(ValueRef::Null)));
    }
    event.insert(
        "trace".into(),
        parse_json(get("trace")?.unwrap_or(ValueRef::Null)),
    );
    event.insert(
        "payload".into(),
        parse_json(get("payload")?.unwrap_or(ValueRef::Null)),
    );
    event.insert(
        "correlation_id".into(),
        match get("correlation_id")? {
            Some(v) => plain(v),
            None => Value::Null,
        },
    );
    event.insert("_source".into(), Value::String(source.into()));
    for key in BUSINESS_CONTEXT.iter().chain(AI_CONTEXT.iter()) {
        if let Some(v) = get(key)? {
            event.insert((*key).into(), plain(v));
        }
    }
    Ok(Value::Object(event))
}
