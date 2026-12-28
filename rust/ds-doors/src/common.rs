//! What the authority doors of `ds client`, `profile`, `project`, `milestone`, `design-brief` and
//! `task` share: emitting one event, reading a row as the JSON Python's `dict(row)` prints, and
//! the check that the authority is the one these doors were ported against.

use rusqlite::types::ValueRef;
use rusqlite::Connection;
use serde_json::{json, Map, Value};

use crate::emit::{self, sdlc_trace};
use crate::{DoorError, Env, Result};

/// Write one `sdlc` event to the spool, as `spool.writer.write_event(CanonicalEventEnvelope(...)
/// .to_dict())` does. `keys` are the trace's attribution keys in the order the door spells them.
/// `Err` is Python's `f"{type(exc).__name__}: {exc}"[:200]`.
pub fn emit_sdlc(
    env: &Env,
    event_type: &str,
    payload: Value,
    keys: &[(&str, Value)],
    at: &str,
) -> std::result::Result<(), String> {
    let trace = sdlc_trace(keys, None);
    let doc = emit::envelope(env, event_type, payload, "info", trace, at);
    emit::spool_event(env, &doc)
}

/// One SQLite value as JSON. A real number is refused: Python prints it with `repr`, which
/// differs from the JSON writer here, and no column these doors read holds one.
pub fn cell(v: ValueRef<'_>) -> Result<Value> {
    Ok(match v {
        ValueRef::Null => Value::Null,
        ValueRef::Integer(i) => json!(i),
        ValueRef::Text(t) => json!(String::from_utf8_lossy(t)),
        ValueRef::Real(_) | ValueRef::Blob(_) => {
            return Err(DoorError::Refused(
                "a REAL or BLOB column in a row a door prints (Python prints it differently)"
                    .into(),
            ))
        }
    })
}

/// `[dict(r) for r in conn.execute(sql, params)]`: each row an object keyed by column name.
pub fn rows(
    conn: &Connection,
    sql: &str,
    params: impl rusqlite::Params,
) -> Result<Vec<Map<String, Value>>> {
    let mut stmt = conn.prepare(sql)?;
    let names: Vec<String> = stmt.column_names().iter().map(|s| s.to_string()).collect();
    let mut cursor = stmt.query(params)?;
    let mut out = Vec::new();
    while let Some(row) = cursor.next()? {
        let mut m = Map::new();
        for (i, n) in names.iter().enumerate() {
            m.insert(n.clone(), cell(row.get_ref(i)?)?);
        }
        out.push(m);
    }
    Ok(out)
}

/// The same rows as a JSON array.
pub fn rows_json(
    conn: &Connection,
    sql: &str,
    params: impl rusqlite::Params,
) -> Result<Vec<Value>> {
    Ok(rows(conn, sql, params)?
        .into_iter()
        .map(Value::Object)
        .collect())
}

/// Does `table` have a column called `column` (`PRAGMA table_info`)?
pub fn has_column(conn: &Connection, table: &str, column: &str) -> Result<bool> {
    let mut stmt = conn.prepare(&format!("PRAGMA table_info({table})"))?;
    let mut cursor = stmt.query([])?;
    while let Some(row) = cursor.next()? {
        let name: String = row.get(1)?;
        if name == column {
            return Ok(true);
        }
    }
    Ok(false)
}

/// An object from `(key, value)` pairs, in order.
pub fn object(pairs: Vec<(&str, Value)>) -> Value {
    let mut m = Map::new();
    for (k, v) in pairs {
        m.insert(k.to_string(), v);
    }
    Value::Object(m)
}

/// `{"ok": false, "error": message}`.
pub fn refusal(message: impl Into<String>) -> Value {
    json!({"ok": false, "error": message.into()})
}

/// `result.get("ok")` is truthy.
pub fn ok(doc: &Value) -> bool {
    crate::is_ok(doc)
}

/// `str(e)[:200]`-free: the error text Python's `f"...: {exc}"` interpolates for a failed spool
/// write (the message without the class name).
pub fn exc_message(text: &str) -> String {
    match text.split_once(": ") {
        Some((_class, message)) => message.to_string(),
        None => text.to_string(),
    }
}
