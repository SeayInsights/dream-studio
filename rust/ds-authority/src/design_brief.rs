//! `DesignBriefProjection`: `business_design_briefs` from `design_brief.*` events
//! (`core/projections/design_brief_projection.py`).

use rusqlite::{params_from_iter, Connection};
use serde_json::Value;

use crate::common::{
    already_processed, bind, id_text, or_default, payload_of, py_or, required_text, text, trace_of,
};
use crate::error::Result;

const TABLE: &str = "business_design_briefs";

/// The only columns `design_brief.updated` may write.
const UPDATABLE_FIELDS: [&str; 7] = [
    "purpose",
    "audience",
    "tone",
    "design_system",
    "font_pairing",
    "brand_tokens",
    "raw_output",
];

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

    let brief = py_or(trace.get("brief_id"), payload.get("brief_id"));
    let Some(brief_id) = id_text("brief_id", &brief)?.filter(|s| !s.is_empty()) else {
        return Ok(0);
    };
    let project_id = id_text(
        "project_id",
        &py_or(trace.get("project_id"), payload.get("project_id")),
    )?;
    let bid = brief_id.as_str();

    if event_type == "design_brief.created" {
        let status = bind("status", &or_default(&payload, "status", "draft".into()))?;
        let project = project_id
            .as_deref()
            .map(text)
            .unwrap_or(rusqlite::types::Value::Null);
        conn.execute(
            &format!(
                "INSERT OR IGNORE INTO {TABLE} \
                 (brief_id, project_id, status, created_at, updated_at, source_event_id, \
                  last_event_id) VALUES (?, ?, ?, ?, ?, ?, ?)"
            ),
            params_from_iter([
                text(bid),
                project.clone(),
                status,
                text(ts),
                text(now),
                text(event_id),
                text(event_id),
            ]),
        )?;
        conn.execute(
            &format!(
                "UPDATE {TABLE} SET project_id = COALESCE(project_id, ?), \
                   created_at = COALESCE(created_at, ?), \
                   source_event_id = COALESCE(source_event_id, ?), updated_at = ? \
                 WHERE brief_id = ?"
            ),
            params_from_iter([project, text(ts), text(event_id), text(now), text(bid)]),
        )?;
        return Ok(1);
    }

    // The skeleton needs a project (the column is NOT NULL); without one it is skipped and the
    // update below finds no row.
    if let Some(p) = &project_id {
        conn.execute(
            &format!(
                "INSERT OR IGNORE INTO {TABLE} (brief_id, project_id, status, created_at, \
                 updated_at) VALUES (?, ?, 'draft', ?, ?)"
            ),
            params_from_iter([text(bid), text(p), text(now), text(now)]),
        )?;
    }

    match event_type {
        "design_brief.updated" => {
            let field = payload.get("field").and_then(Value::as_str);
            let Some(field) = field.filter(|f| UPDATABLE_FIELDS.contains(f)) else {
                return Ok(0);
            };
            let value = bind(
                "new_value",
                payload.get("new_value").unwrap_or(&Value::Null),
            )?;
            conn.execute(
                &format!(
                    "UPDATE {TABLE} SET {field} = ?, updated_at = ?, last_event_id = ? \
                     WHERE brief_id = ? AND status != 'locked'"
                ),
                params_from_iter([value, text(now), text(event_id), text(bid)]),
            )?;
            Ok(1)
        }
        "design_brief.locked" => {
            conn.execute(
                &format!(
                    "UPDATE {TABLE} SET status = 'locked', updated_at = ?, last_event_id = ? \
                     WHERE brief_id = ? AND status != 'locked'"
                ),
                params_from_iter([text(now), text(event_id), text(bid)]),
            )?;
            Ok(1)
        }
        "design_brief.deleted" => {
            conn.execute(
                &format!(
                    "UPDATE {TABLE} SET status = 'deleted', updated_at = ?, last_event_id = ? \
                     WHERE brief_id = ?"
                ),
                params_from_iter([text(now), text(event_id), text(bid)]),
            )?;
            Ok(1)
        }
        _ => Ok(0),
    }
}
