//! `ds work-order delete` (`core/work_orders/mutations.py`: `delete_work_order`).
//!
//! The row stays with status `deleted` and so do its tasks. Python writes the rows and the
//! operator's words (an `operator_decision` artifact) in one transaction, commits, and only then
//! spools `task.deleted` for each task that was not already deleted and `work_order.deleted`.
//! A failed spool write is the one failure the document reports (`event_write_error`, `ok`
//! false); a failed artifact write is reported too (`artifact_error`) but does not undo the rows.

use ds_authority::artifacts;
use ds_authority::lifecycle::status_for_event;
use ds_authority::pytext;
use rusqlite::OptionalExtension;
use serde_json::{json, Map, Value};

use crate::emit::{self, sdlc_trace};
use crate::{exc_text, open, Env, Result};

fn opt(v: &Option<String>) -> Value {
    v.as_ref().map(|s| json!(s)).unwrap_or(Value::Null)
}

/// `_record_operator_words`: the artifact, or Python's `f"{type(exc).__name__}: {exc}"[:200]`.
fn record_operator_words(
    conn: &rusqlite::Connection,
    work_order_id: &str,
    message: &str,
    from_status: &Option<String>,
    now: &str,
) -> Option<String> {
    let body = json!({
        "decision": "delete",
        "message": message,
        "from_status": opt(from_status),
        "recorded_at": now,
    });
    let content = ds_events::pyjson::dumps(&body);
    match artifacts::set_wo_artifact(
        conn,
        work_order_id,
        "operator_decision",
        &content,
        "delete",
        now,
        None,
    ) {
        Ok(_) => None,
        Err(ds_authority::AuthorityError::Sqlite(e)) => Some(crate::sqlite_exc_text(&e)),
        Err(other) => Some(exc_text("RuntimeError", &other.to_string())),
    }
}

/// `delete_work_order`.
pub fn delete_work_order(env: &Env, work_order_id: &str, reason: &str) -> Result<Value> {
    let message = pytext::strip(reason);
    if message.is_empty() {
        return Ok(json!({
            "ok": false,
            "error": "Deleting a work order needs the operator's reason.",
        }));
    }
    let conn = open(env)?;
    type Row = (
        Option<String>,
        Option<String>,
        Option<String>,
        Option<String>,
    );
    let wo: Option<Row> = conn
        .query_row(
            "SELECT title, project_id, milestone_id, status FROM business_work_orders \
             WHERE work_order_id = ?",
            [work_order_id],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
        )
        .optional()?;
    let Some((title, project_id, milestone_id, current)) = wo else {
        return Ok(json!({
            "ok": false,
            "error": format!("Work order not found: {work_order_id}"),
        }));
    };
    let deleted = status_for_event("work_order.deleted").unwrap_or("deleted");
    if current.as_deref() == Some(deleted) {
        return Ok(json!({
            "ok": false,
            "error": format!("Work order {work_order_id} is already deleted."),
            "status": opt(&current),
        }));
    }
    let tasks: Vec<(String, Option<String>, Option<String>)> = {
        let mut stmt = conn.prepare(
            "SELECT task_id, status, project_id FROM business_tasks WHERE work_order_id = ?",
        )?;
        let rows = stmt.query_map([work_order_id], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?;
        rows.collect::<std::result::Result<_, _>>()?
    };

    let now = env.now();
    let tx = conn.unchecked_transaction()?;
    tx.execute(
        "UPDATE business_tasks SET status = ?, updated_at = ? WHERE work_order_id = ? AND status != ?",
        rusqlite::params![deleted, now, work_order_id, deleted],
    )?;
    let landed = tx.execute(
        "UPDATE business_work_orders SET status = ?, updated_at = ?, last_updated_at = ? \
         WHERE work_order_id = ? AND status != ?",
        rusqlite::params![deleted, now, now, work_order_id, deleted],
    )?;
    if landed == 0 {
        // Python returns from inside its `with`, which commits what was written (the tasks).
        tx.commit()?;
        return Ok(json!({
            "ok": false,
            "error": format!("Work order {work_order_id} changed while it was being deleted."),
            "status": opt(&current),
        }));
    }
    let artifact_error = record_operator_words(&tx, work_order_id, message, &current, &now);
    tx.commit()?;

    let event_write_error = emit_events(
        env,
        work_order_id,
        &title,
        &project_id,
        &milestone_id,
        &current,
        message,
        &tasks,
        &now,
    );
    let tasks_deleted: Vec<Value> = tasks
        .iter()
        .filter(|(_, status, _)| status.as_deref() != Some(deleted))
        .map(|(id, status, _)| json!({"task_id": id, "from_status": opt(status)}))
        .collect();
    let mut doc = Map::new();
    doc.insert("ok".into(), json!(event_write_error.is_none()));
    doc.insert("work_order_id".into(), json!(work_order_id));
    doc.insert("title".into(), opt(&title));
    doc.insert("status".into(), json!("deleted"));
    doc.insert("from_status".into(), opt(&current));
    doc.insert("reason".into(), json!(message));
    doc.insert("tasks_deleted".into(), Value::Array(tasks_deleted));
    if let Some(e) = artifact_error {
        doc.insert("artifact_error".into(), json!(e));
    }
    if let Some(e) = event_write_error {
        doc.insert("event_write_error".into(), json!(e));
    }
    Ok(Value::Object(doc))
}

/// `_emit_delete_events`: `None` when every event is spooled, else the first failure's text.
#[allow(clippy::too_many_arguments)]
fn emit_events(
    env: &Env,
    work_order_id: &str,
    title: &Option<String>,
    project_id: &Option<String>,
    milestone_id: &Option<String>,
    from_status: &Option<String>,
    reason: &str,
    tasks: &[(String, Option<String>, Option<String>)],
    now: &str,
) -> Option<String> {
    let deleted = status_for_event("work_order.deleted").unwrap_or("deleted");
    for (task_id, task_status, task_project) in tasks {
        if task_status.as_deref() == Some(deleted) {
            continue;
        }
        // `task_project or project_id`: an empty or NULL task project falls back.
        let project = match task_project.as_deref() {
            Some(p) if !p.is_empty() => Some(p.to_string()),
            _ => project_id.clone(),
        };
        let project_value = project.as_ref().map(|p| json!(p)).unwrap_or(Value::Null);
        let trace = sdlc_trace(
            &[
                ("project_id", project_value.clone()),
                ("milestone_id", opt(milestone_id)),
                ("work_order_id", json!(work_order_id)),
                ("task_id", json!(task_id)),
            ],
            None,
        );
        let envelope = emit::envelope(
            env,
            "task.deleted",
            json!({
                "task_id": task_id,
                "work_order_id": work_order_id,
                "project_id": project_value,
                "from_status": opt(task_status),
                "deletion_context": "operator_work_order_delete",
            }),
            "info",
            trace,
            now,
        );
        if let Err(e) = emit::spool_event(env, &envelope) {
            return Some(e);
        }
    }
    let trace = sdlc_trace(
        &[
            ("project_id", opt(project_id)),
            ("milestone_id", opt(milestone_id)),
            ("work_order_id", json!(work_order_id)),
        ],
        None,
    );
    let envelope = emit::envelope(
        env,
        "work_order.deleted",
        json!({
            "work_order_id": work_order_id,
            "title": opt(title),
            "project_id": opt(project_id),
            "from_status": opt(from_status),
            "reason": reason,
            "deletion_context": "operator",
        }),
        "info",
        trace,
        now,
    );
    emit::spool_event(env, &envelope).err()
}
