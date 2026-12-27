//! `ProjectProjection`: `business_projects` from `project.*` events
//! (`core/projections/project_projection.py`).

use rusqlite::{params_from_iter, Connection};
use serde_json::Value;

use crate::common::{
    already_processed, bind, id_text, or_default, payload_of, py_or3, required_text, text,
    trace_of, truthy,
};
use crate::error::Result;

const TABLE: &str = "business_projects";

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
    let payload = payload_of(event)?;
    let trace = trace_of(event)?;

    let pid = py_or3(
        event.get("project_id"),
        trace.get("project_id"),
        payload.get("project_id"),
    );
    let Some(project_id) = id_text("project_id", &pid)?.filter(|s| !s.is_empty()) else {
        return Ok(0);
    };
    let pid = project_id.as_str();

    if event_type == "project.created" {
        let name = bind("name", &or_default(&payload, "name", "".into()))?;
        let description = bind(
            "description",
            &or_default(&payload, "description", "".into()),
        )?;
        let status = bind("status", &or_default(&payload, "status", "active".into()))?;
        conn.execute(
            &format!(
                "INSERT OR IGNORE INTO {TABLE} \
                 (project_id, name, description, status, created_at, updated_at, \
                  source_event_id, last_event_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            ),
            params_from_iter([
                text(pid),
                name.clone(),
                description.clone(),
                status,
                text(ts),
                text(now),
                text(event_id),
                text(event_id),
            ]),
        )?;
        conn.execute(
            &format!(
                "UPDATE {TABLE} SET \
                   name = COALESCE(NULLIF(name, ''), ?), \
                   description = COALESCE(NULLIF(description, ''), ?), \
                   created_at = COALESCE(created_at, ?), \
                   source_event_id = COALESCE(source_event_id, ?), \
                   updated_at = ? WHERE project_id = ?"
            ),
            params_from_iter([
                name,
                description,
                text(ts),
                text(event_id),
                text(now),
                text(pid),
            ]),
        )?;
        return Ok(1);
    }

    conn.execute(
        &format!(
            "INSERT OR IGNORE INTO {TABLE} (project_id, name, status, created_at, updated_at) \
             VALUES (?, '', 'active', ?, ?)"
        ),
        params_from_iter([text(pid), text(now), text(now)]),
    )?;

    let status = match event_type {
        "project.activated" => "active",
        "project.deactivated" => "paused",
        "project.deleted" => "deleted",
        "project.client_assigned" => {
            let client = match payload.get("client_id") {
                Some(v) if truthy(v) => v.clone(),
                _ => return Ok(0),
            };
            conn.execute(
                &format!(
                    "UPDATE {TABLE} SET client_id = ?, updated_at = ?, last_event_id = ? \
                     WHERE project_id = ?"
                ),
                params_from_iter([
                    bind("client_id", &client)?,
                    text(now),
                    text(event_id),
                    text(pid),
                ]),
            )?;
            return Ok(1);
        }
        _ => return Ok(0),
    };
    conn.execute(
        &format!(
            "UPDATE {TABLE} SET status = '{status}', updated_at = ?, last_event_id = ? \
             WHERE project_id = ?"
        ),
        params_from_iter([text(now), text(event_id), text(pid)]),
    )?;
    Ok(1)
}
