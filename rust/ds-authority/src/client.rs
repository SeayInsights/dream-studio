//! `ClientProjection`: `business_clients` from `client.*` events
//! (`core/projections/client_projection.py`). The table has no event-id columns, so there is
//! no idempotency check; `INSERT OR IGNORE` and an idempotent status update carry it.

use rusqlite::{params_from_iter, Connection};
use serde_json::Value;

use crate::common::{bind, or_default, payload_of, py_or, required_text, text};
use crate::error::Result;

const TABLE: &str = "business_clients";

pub fn apply_event(conn: &Connection, event: &Value) -> Result<usize> {
    apply_event_at(conn, event, &ds_events::writer::utc_isoformat_now())
}

pub fn apply_event_at(conn: &Connection, event: &Value, now: &str) -> Result<usize> {
    let payload = payload_of(event)?;
    let event_type = required_text(event, "event_type")?;
    // `event.get("event_timestamp") or now`
    let ts = bind(
        "event_timestamp",
        &py_or(
            event.get("event_timestamp"),
            Some(&Value::String(now.into())),
        ),
    )?;
    let client = py_or(payload.get("client_id"), event.get("project_id"));
    if !crate::common::truthy(&client) {
        return Ok(0);
    }
    let client = bind("client_id", &client)?;

    match event_type {
        "client.created" => {
            conn.execute(
                &format!(
                    "INSERT OR IGNORE INTO {TABLE} \
                     (client_id, name, description, status, created_at, updated_at) \
                     VALUES (?, ?, ?, 'active', ?, ?)"
                ),
                params_from_iter([
                    client,
                    bind("name", &or_default(&payload, "name", "".into()))?,
                    bind(
                        "description",
                        &or_default(&payload, "description", "".into()),
                    )?,
                    ts,
                    text(now),
                ]),
            )?;
            Ok(1)
        }
        "client.archived" | "client.deleted" => {
            let status = if event_type == "client.archived" {
                "archived"
            } else {
                "deleted"
            };
            conn.execute(
                &format!("UPDATE {TABLE} SET status = ?, updated_at = ? WHERE client_id = ?"),
                params_from_iter([text(status), text(now), client]),
            )?;
            Ok(1)
        }
        _ => Ok(0),
    }
}
