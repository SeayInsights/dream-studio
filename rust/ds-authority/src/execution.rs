//! `execution_events` from `execution.*` events (`projections/core/execution_events_projection.py`).
//!
//! The spool ingestor calls this with the event dict it just wrote, not with a canonical row,
//! and ignores any error. The check for an earlier projection of the same event is a read of
//! `_built_from_event_id`, so replaying an event is a no-op.

use rusqlite::types::Value as Sql;
use rusqlite::{params_from_iter, Connection, OptionalExtension};
use serde_json::{Map, Value};

use crate::common::{bind, payload_of, py_or, text, trace_of, truthy};
use crate::error::Result;
use ds_events::pyjson::dumps;

pub const PROJECTED_EVENT_TYPES: [&str; 3] = [
    "execution.started",
    "execution.completed",
    "execution.failed",
];

/// Payload keys that are columns, not metadata.
const PAYLOAD_META_EXCLUDE: [&str; 4] = [
    "event_name",
    "source_refs",
    "evidence_refs",
    "outcome_status",
];

const TRACE_COLUMNS: [&str; 13] = [
    "project_id",
    "milestone_id",
    "task_id",
    "process_run_id",
    "actor_type",
    "actor_id",
    "agent_id",
    "skill_id",
    "workflow_id",
    "hook_id",
    "tool_id",
    "model_id",
    "adapter_id",
];

/// Project one event. Returns whether a row was written.
pub fn apply(conn: &Connection, event: &Value) -> Result<bool> {
    let event_type = event
        .get("event_type")
        .and_then(Value::as_str)
        .unwrap_or("");
    if !PROJECTED_EVENT_TYPES.contains(&event_type) {
        return Ok(false);
    }
    let source_event_id = match event.get("event_id") {
        Some(v) if truthy(v) => v,
        _ => return Ok(false),
    };
    let source = bind("event_id", source_event_id)?;
    // An unreadable table (a very old database) is "nothing to do", as in Python.
    match conn
        .query_row(
            "SELECT 1 FROM execution_events WHERE _built_from_event_id = ?",
            [&source],
            |_| Ok(()),
        )
        .optional()
    {
        Ok(Some(())) => return Ok(false),
        Ok(None) => {}
        Err(rusqlite::Error::SqliteFailure(..)) => return Ok(false),
        Err(e) => return Err(e.into()),
    }

    let trace = trace_of(event)?;
    let payload = payload_of(event)?;
    let metadata: Map<String, Value> = payload
        .iter()
        .filter(|(k, _)| !PAYLOAD_META_EXCLUDE.contains(&k.as_str()))
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();

    let refs = |key: &str| match payload.get(key) {
        Some(v) if truthy(v) => dumps(v),
        _ => "[]".to_string(),
    };
    let event_name = bind(
        "event_name",
        &py_or(
            payload.get("event_name"),
            Some(&Value::String(event_type.into())),
        ),
    )?;
    let from_trace = |key: &str| bind(key, trace.get(key).unwrap_or(&Value::Null));
    // `payload.get("outcome_status")`, not an `or`: a falsy value is stored as it is.
    let outcome = bind(
        "outcome_status",
        payload.get("outcome_status").unwrap_or(&Value::Null),
    )?;

    let mut values: Vec<Sql> = vec![text(&uuid_v4()), text(event_type), event_name];
    for key in &TRACE_COLUMNS {
        values.push(from_trace(key)?);
    }
    values.push(text(&refs("source_refs")));
    values.push(text(&refs("evidence_refs")));
    values.push(text(&dumps(&Value::Object(metadata))));
    values.push(outcome);
    values.push(source);

    conn.execute(
        "INSERT INTO execution_events (\
            event_id, event_type, event_name, project_id, milestone_id, task_id, \
            process_run_id, actor_type, actor_id, agent_id, skill_id, workflow_id, \
            hook_id, tool_id, model_id, adapter_id, \
            source_refs_json, evidence_refs_json, metadata_json, \
            outcome_status, _built_from_event_id\
         ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        params_from_iter(values),
    )?;
    Ok(true)
}

fn uuid_v4() -> String {
    uuid::Uuid::new_v4().to_string()
}
