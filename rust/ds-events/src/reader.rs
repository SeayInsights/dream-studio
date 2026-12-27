//! Port of `EventStore.query_events`: read events back from the `canonical_events` view.

use rusqlite::{params_from_iter, Connection};
use serde_json::{Map, Value};

use crate::error::{EventsError, Result};
use crate::writer::bind;

#[derive(Debug, Clone)]
pub struct EventQuery {
    /// SQL `LIKE` pattern, so `%` is a wildcard. Empty means no filter, as in Python.
    pub event_type: Option<String>,
    pub start_time: Option<String>,
    pub end_time: Option<String>,
    /// `(key, value)` pairs matched against `json_extract(trace, '$.key')`.
    pub trace_filter: Vec<(String, Value)>,
    pub limit: i64,
}

impl Default for EventQuery {
    fn default() -> Self {
        Self {
            event_type: None,
            start_time: None,
            end_time: None,
            trace_filter: Vec::new(),
            limit: 100,
        }
    }
}

fn nonempty(s: &Option<String>) -> Option<&str> {
    s.as_deref().filter(|s| !s.is_empty())
}

/// A trace key goes into the SQL text (`'$.key'` cannot be a bound parameter). Python
/// interpolates whatever it is given; this port accepts only identifier characters, so a
/// key can never carry SQL. Every key the repository filters on passes.
fn checked_key(key: &str) -> Result<&str> {
    if !key.is_empty() && key.chars().all(|c| c.is_ascii_alphanumeric() || c == '_') {
        Ok(key)
    } else {
        Err(EventsError::BadTraceKey(key.to_string()))
    }
}

fn truthy_str(s: &Option<String>) -> Option<&str> {
    s.as_deref().filter(|s| !s.is_empty())
}

pub fn query_events(conn: &Connection, q: &EventQuery) -> Result<Vec<Value>> {
    let mut sql = String::from("SELECT * FROM canonical_events WHERE 1=1");
    let mut params: Vec<rusqlite::types::Value> = Vec::new();

    if let Some(t) = nonempty(&q.event_type) {
        sql.push_str(" AND event_type LIKE ?");
        params.push(t.to_string().into());
    }
    if let Some(t) = nonempty(&q.start_time) {
        sql.push_str(" AND timestamp >= ?");
        params.push(t.to_string().into());
    }
    if let Some(t) = nonempty(&q.end_time) {
        sql.push_str(" AND timestamp <= ?");
        params.push(t.to_string().into());
    }
    for (key, value) in &q.trace_filter {
        sql.push_str(&format!(
            " AND json_extract(trace, '$.{}') = ?",
            checked_key(key)?
        ));
        params.push(bind(value)?);
    }
    sql.push_str(" ORDER BY timestamp DESC LIMIT ?");
    params.push(q.limit.into());

    let mut stmt = conn.prepare(&sql)?;
    let mut rows = stmt.query(params_from_iter(params))?;
    let mut events = Vec::new();
    while let Some(row) = rows.next()? {
        let text = |name: &str| row.get::<_, Option<String>>(name);
        let mut event = Map::new();
        event.insert(
            "event_id".into(),
            Value::from(row.get::<_, String>("event_id")?),
        );
        event.insert(
            "event_type".into(),
            Value::from(row.get::<_, String>("event_type")?),
        );
        event.insert(
            "timestamp".into(),
            Value::from(row.get::<_, String>("timestamp")?),
        );
        event.insert(
            "trace".into(),
            serde_json::from_str(&row.get::<_, String>("trace")?)?,
        );
        event.insert(
            "severity".into(),
            Value::from(row.get::<_, String>("severity")?),
        );
        event.insert(
            "payload".into(),
            serde_json::from_str(&row.get::<_, String>("payload")?)?,
        );
        if let Some(actor) = truthy_str(&text("actor")?) {
            event.insert("actor".into(), serde_json::from_str(actor)?);
        }
        if let Some(score) = row.get::<_, Option<f64>>("confidence_score")? {
            event.insert("confidence_score".into(), Value::from(score));
        }
        if let Some(source) = truthy_str(&text("source_type")?) {
            event.insert("source_type".into(), Value::from(source));
        }
        events.push(Value::Object(event));
    }
    Ok(events)
}
