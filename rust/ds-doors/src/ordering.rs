//! `ds work-order set-order`, `add-dep` and `remove-dep` (`core/work_orders/ordering.py`:
//! `set_sequence_order`, `add_dependency`, `remove_dependency`).
//!
//! Python writes the row first and spools the event after, and a failed spool write is
//! swallowed (`strict_event` is off for the command line). No projection tick follows.

use ds_authority::pytext;
use rusqlite::OptionalExtension;
use serde_json::{json, Value};

use crate::emit::{self, sdlc_trace};
use crate::{open, DoorError, Env, Result};

fn opt(v: &Option<String>) -> Value {
    v.as_ref().map(|s| json!(s)).unwrap_or(Value::Null)
}

fn not_found(work_order_id: &str) -> Value {
    json!({"ok": false, "error": format!("Work order {} not found", pytext::repr_str(work_order_id))})
}

/// `_emit_event`: an `info` event carrying `domain`, the work order and its project.
fn emit_event(
    env: &Env,
    event_type: &str,
    payload: Value,
    work_order_id: &str,
    project_id: &Option<String>,
    now: &str,
) {
    let trace = sdlc_trace(
        &[
            ("work_order_id", json!(work_order_id)),
            ("project_id", opt(project_id)),
        ],
        None,
    );
    let envelope = emit::envelope(env, event_type, payload, "info", trace, now);
    let _ = emit::spool_event(env, &envelope);
}

/// `set_sequence_order`: sparse convention, 10, 20, 30.
pub fn set_sequence_order(env: &Env, work_order_id: &str, sequence_order: i64) -> Result<Value> {
    let conn = open(env)?;
    let now = env.now();
    let row: Option<(Option<String>, Option<String>)> = conn
        .query_row(
            "SELECT title, project_id FROM business_work_orders WHERE work_order_id = ?",
            [work_order_id],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    let Some((title, project_id)) = row else {
        return Ok(not_found(work_order_id));
    };
    conn.execute(
        "UPDATE business_work_orders SET sequence_order = ?, updated_at = ?, last_updated_at = ? \
         WHERE work_order_id = ?",
        rusqlite::params![sequence_order, now, now, work_order_id],
    )?;
    emit_event(
        env,
        "work_order.reordered",
        json!({
            "work_order_id": work_order_id,
            "title": opt(&title),
            "sequence_order": sequence_order,
            "project_id": opt(&project_id),
        }),
        work_order_id,
        &project_id,
        &now,
    );
    Ok(json!({"ok": true, "work_order_id": work_order_id, "sequence_order": sequence_order}))
}

/// `add_dependency`: `work_order_id` waits for `depends_on_id` to close.
pub fn add_dependency(env: &Env, work_order_id: &str, depends_on_id: &str) -> Result<Value> {
    if work_order_id == depends_on_id {
        return Ok(json!({"ok": false, "error": "A work order cannot depend on itself"}));
    }
    let conn = open(env)?;
    let now = env.now();
    let wo: Option<Option<String>> = conn
        .query_row(
            "SELECT project_id FROM business_work_orders WHERE work_order_id = ?",
            [work_order_id],
            |r| r.get(0),
        )
        .optional()?;
    let Some(project_id) = wo else {
        return Ok(not_found(work_order_id));
    };
    let dep: Option<String> = conn
        .query_row(
            "SELECT work_order_id FROM business_work_orders WHERE work_order_id = ?",
            [depends_on_id],
            |r| r.get(0),
        )
        .optional()?;
    if dep.is_none() {
        return Ok(json!({"ok": false, "error": format!(
            "Dependency target {} not found", pytext::repr_str(depends_on_id))}));
    }
    let tx = conn.unchecked_transaction()?;
    let inserted = tx.execute(
        "INSERT INTO work_order_dependencies (work_order_id, depends_on_id, created_at) \
         VALUES (?, ?, ?)",
        rusqlite::params![work_order_id, depends_on_id, now],
    );
    match inserted {
        Ok(_) => {}
        Err(e) if ds_authority::error::py_message(&e).contains("UNIQUE constraint failed") => {
            return Ok(json!({"ok": true, "already_exists": true}));
        }
        // Any other failure is a traceback in Python; nothing has been written.
        Err(e) => return Err(DoorError::Sqlite(e)),
    }
    tx.execute(
        "UPDATE business_work_orders SET updated_at = ?, last_updated_at = ? \
         WHERE work_order_id = ?",
        rusqlite::params![now, now, work_order_id],
    )?;
    tx.commit()?;
    emit_event(
        env,
        "work_order.dependency_added",
        json!({
            "work_order_id": work_order_id,
            "depends_on_id": depends_on_id,
            "project_id": opt(&project_id),
        }),
        work_order_id,
        &project_id,
        &now,
    );
    Ok(json!({"ok": true, "work_order_id": work_order_id, "depends_on_id": depends_on_id}))
}

/// `remove_dependency`.
pub fn remove_dependency(env: &Env, work_order_id: &str, depends_on_id: &str) -> Result<Value> {
    let conn = open(env)?;
    let now = env.now();
    let wo: Option<Option<String>> = conn
        .query_row(
            "SELECT project_id FROM business_work_orders WHERE work_order_id = ?",
            [work_order_id],
            |r| r.get(0),
        )
        .optional()?;
    let Some(project_id) = wo else {
        return Ok(not_found(work_order_id));
    };
    let tx = conn.unchecked_transaction()?;
    let removed = tx.execute(
        "DELETE FROM work_order_dependencies WHERE work_order_id = ? AND depends_on_id = ?",
        rusqlite::params![work_order_id, depends_on_id],
    )?;
    if removed == 0 {
        return Ok(json!({"ok": false, "error": "Dependency edge not found"}));
    }
    tx.execute(
        "UPDATE business_work_orders SET updated_at = ?, last_updated_at = ? \
         WHERE work_order_id = ?",
        rusqlite::params![now, now, work_order_id],
    )?;
    tx.commit()?;
    emit_event(
        env,
        "work_order.dependency_removed",
        json!({
            "work_order_id": work_order_id,
            "depends_on_id": depends_on_id,
            "project_id": opt(&project_id),
        }),
        work_order_id,
        &project_id,
        &now,
    );
    Ok(json!({"ok": true, "work_order_id": work_order_id, "depends_on_id": depends_on_id}))
}
