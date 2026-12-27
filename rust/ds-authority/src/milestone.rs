//! `MilestoneProjection`: `business_milestones` from `milestone.*` events
//! (`core/projections/milestone_projection.py`).

use rusqlite::types::Value as Sql;
use rusqlite::{params_from_iter, Connection};
use serde_json::{Map, Value};

use crate::common::{
    already_processed, bind, id_text, opt_text, py_or, required_text, text, truthy,
};
use crate::error::{AuthorityError, Result};

const TABLE: &str = "business_milestones";
const PENDING: &str = "(pending)";

/// `payload.get(key) or default`.
fn or_default(payload: &Map<String, Value>, key: &str, default: Value) -> Value {
    match payload.get(key) {
        Some(v) if truthy(v) => v.clone(),
        _ => default,
    }
}

/// Apply one canonical event, stamping `now` as the wall clock.
pub fn apply_event(conn: &Connection, event: &Value) -> Result<usize> {
    apply_event_at(conn, event, &ds_events::writer::utc_isoformat_now())
}

pub fn apply_event_at(conn: &Connection, event: &Value, now: &str) -> Result<usize> {
    let event_id = required_text(event, "event_id")?;
    if already_processed(conn, TABLE, event_id)? {
        return Ok(0);
    }
    let event_type = required_text(event, "event_type")?;
    let ts = required_text(event, "event_timestamp")?;
    let empty = Value::Object(Map::new());
    let payload = match event.get("payload") {
        Some(v) if truthy(v) => v,
        _ => &empty,
    };
    let Value::Object(payload) = payload else {
        return Err(AuthorityError::Unbindable {
            field: "payload".into(),
            why: "a payload must be an object",
        });
    };
    let trace = match event.get("trace") {
        Some(v) if truthy(v) => v.clone(),
        _ => Value::Object(Map::new()),
    };
    let Value::Object(trace) = &trace else {
        return Err(AuthorityError::Unbindable {
            field: "trace".into(),
            why: "a trace must be an object",
        });
    };

    let milestone_id = py_or(event.get("milestone_id"), trace.get("milestone_id"));
    let Some(milestone_id) = id_text("milestone_id", &milestone_id)?.filter(|s| !s.is_empty())
    else {
        return Ok(0);
    };
    let project_id = id_text(
        "project_id",
        &py_or(event.get("project_id"), trace.get("project_id")),
    )?;
    let mid = milestone_id.as_str();

    if event_type == "milestone.created" {
        let title = or_default(payload, "title", Value::String(PENDING.into()));
        let row = [
            text(mid),
            opt_text(project_id.as_deref()),
            bind("title", &title)?,
            bind(
                "description",
                payload.get("description").unwrap_or(&Value::Null),
            )?,
            bind("status", &or_default(payload, "status", "pending".into()))?,
            bind("order_index", &or_default(payload, "order_index", 0.into()))?,
            text(ts),
            text(now),
            text(event_id),
            text(event_id),
        ];
        conn.execute(
            &format!(
                "INSERT OR IGNORE INTO {TABLE} \
                 (milestone_id, project_id, title, description, status, order_index, \
                  created_at, updated_at, source_event_id, last_event_id) \
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            ),
            params_from_iter(row.iter()),
        )?;
        // Backfill what an out-of-order skeleton lacked. `order_index` and `status` are not
        // patched, as in Python.
        let [id, project, title, description, ..] = &row;
        conn.execute(
            &format!(
                "UPDATE {TABLE} SET \
                   project_id = COALESCE(project_id, ?), \
                   title = COALESCE(CASE WHEN title = '(pending)' THEN ? ELSE NULL END, title, ?), \
                   description = COALESCE(description, ?), \
                   created_at = COALESCE(created_at, ?), \
                   source_event_id = COALESCE(source_event_id, ?), \
                   updated_at = ? \
                 WHERE milestone_id = ?"
            ),
            params_from_iter([
                project,
                title,
                title,
                description,
                &text(ts),
                &text(event_id),
                &text(now),
                id,
            ]),
        )?;
        return Ok(1);
    }

    conn.execute(
        &format!(
            "INSERT OR IGNORE INTO {TABLE} \
             (milestone_id, project_id, title, status, created_at, updated_at) \
             VALUES (?, ?, '(pending)', 'pending', ?, ?)"
        ),
        params_from_iter([
            text(mid),
            opt_text(project_id.as_deref()),
            text(now),
            text(now),
        ]),
    )?;
    let status = match event_type {
        "milestone.completed" => "complete",
        "milestone.deleted" => "deleted",
        _ => return Ok(0),
    };
    conn.execute(
        &format!(
            "UPDATE {TABLE} SET status = '{status}', updated_at = ?, last_event_id = ? \
             WHERE milestone_id = ?"
        ),
        params_from_iter([text(now), text(event_id), Sql::Text(mid.to_string())]),
    )?;
    Ok(1)
}
