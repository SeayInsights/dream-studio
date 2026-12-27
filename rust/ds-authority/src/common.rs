//! Helpers shared by the projections: Python truthiness, the value `sqlite3` would bind, and
//! the idempotency check.

use rusqlite::types::Value as Sql;
use rusqlite::{Connection, OptionalExtension};
use serde_json::Value;

use crate::error::{AuthorityError, Result};

/// Python truthiness of a JSON value.
pub(crate) fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// `a or b` over optional JSON members; an absent `b` is `None` (Python's `get` default).
pub(crate) fn py_or<'a>(a: Option<&'a Value>, b: Option<&'a Value>) -> Value {
    match a {
        Some(v) if truthy(v) => v.clone(),
        _ => b.cloned().unwrap_or(Value::Null),
    }
}

/// An id that must be text. Python would bind any scalar; the port refuses the rest rather
/// than store a differently-typed value.
pub(crate) fn id_text(field: &str, v: &Value) -> Result<Option<String>> {
    match v {
        Value::Null => Ok(None),
        Value::String(s) => Ok(Some(s.clone())),
        _ => Err(AuthorityError::Unbindable {
            field: field.to_string(),
            why: "an id must be a string",
        }),
    }
}

/// What `sqlite3` would bind for a JSON value.
pub(crate) fn bind(field: &str, v: &Value) -> Result<Sql> {
    Ok(match v {
        Value::Null => Sql::Null,
        Value::Bool(b) => Sql::Integer(i64::from(*b)),
        Value::String(s) => Sql::Text(s.clone()),
        Value::Number(n) => match (n.as_i64(), n.as_f64()) {
            (Some(i), _) => Sql::Integer(i),
            (None, Some(f)) if !n.is_u64() => Sql::Real(f),
            _ => {
                return Err(AuthorityError::Unbindable {
                    field: field.to_string(),
                    why: "integer out of SQLite's range",
                })
            }
        },
        Value::Array(_) | Value::Object(_) => {
            return Err(AuthorityError::Unbindable {
                field: field.to_string(),
                why: "a container cannot be a column value",
            })
        }
    })
}

pub(crate) fn text(s: &str) -> Sql {
    Sql::Text(s.to_string())
}

pub(crate) fn opt_text(s: Option<&str>) -> Sql {
    s.map(text).unwrap_or(Sql::Null)
}

pub(crate) fn already_processed(conn: &Connection, table: &str, event_id: &str) -> Result<bool> {
    Ok(conn
        .query_row(
            &format!(
                "SELECT 1 FROM {table} WHERE source_event_id = ?1 OR last_event_id = ?1 LIMIT 1"
            ),
            [event_id],
            |_| Ok(()),
        )
        .optional()?
        .is_some())
}

pub(crate) fn required_text<'a>(event: &'a Value, key: &'static str) -> Result<&'a str> {
    event
        .get(key)
        .and_then(Value::as_str)
        .ok_or(AuthorityError::MissingField(key))
}

/// `event.get("payload") or {}`, which must be an object.
pub(crate) fn payload_of(event: &Value) -> Result<serde_json::Map<String, Value>> {
    match event.get("payload") {
        Some(v) if truthy(v) => match v {
            Value::Object(o) => Ok(o.clone()),
            _ => Err(AuthorityError::Unbindable {
                field: "payload".into(),
                why: "a payload must be an object",
            }),
        },
        _ => Ok(serde_json::Map::new()),
    }
}

/// `event.get("trace") or {}`, which must be an object.
pub(crate) fn trace_of(event: &Value) -> Result<serde_json::Map<String, Value>> {
    match event.get("trace") {
        Some(v) if truthy(v) => match v {
            Value::Object(o) => Ok(o.clone()),
            _ => Err(AuthorityError::Unbindable {
                field: "trace".into(),
                why: "a trace must be an object",
            }),
        },
        _ => Ok(serde_json::Map::new()),
    }
}

/// `a or b or c` over optional JSON members: the first truthy, else the last.
pub(crate) fn py_or3(a: Option<&Value>, b: Option<&Value>, c: Option<&Value>) -> Value {
    let rest = py_or(b, c);
    py_or(a, Some(&rest))
}

/// `payload.get(key) or default`.
pub(crate) fn or_default(
    payload: &serde_json::Map<String, Value>,
    key: &str,
    default: Value,
) -> Value {
    match payload.get(key) {
        Some(v) if truthy(v) => v.clone(),
        _ => default,
    }
}
