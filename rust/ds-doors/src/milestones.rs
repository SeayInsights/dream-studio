//! `ds milestone` (`core/milestones/{mutations,operator,queries}.py`,
//! `interfaces/cli/commands/milestone.py`): create, list, close with the operator's message,
//! and delete of a milestone that holds no work orders.
//!
//! Not ported, left to Python (see `rust/CUTOVER.md`): `close` without `--message` (the gate
//! roster over the milestone artifacts under `.planning/`), `status` (the work-order type
//! registry and the same artifacts), and `delete` of a milestone that still has work orders (it
//! deletes each through the work-order delete door, which writes an `operator_decision`
//! artifact and one event per task).

use ds_authority::pytext;
use rusqlite::OptionalExtension;
use serde_json::{json, Value};

use crate::common::{emit_sdlc, object, refusal, rows_json};
use crate::emit;
use crate::{open, DoorError, Env, Result};

/// The shortest description a milestone is admitted with, in characters.
const MIN_DESCRIPTION_CHARS: usize = 50;
const COMPLETE: &str = "complete";
const ABANDONED: &[&str] = &["deleted"];

/// `create_milestone`: emit `milestone.created`, project it, report.
pub fn create_milestone(
    env: &Env,
    project_id: &str,
    title: &str,
    description: &str,
    order_index: i64,
) -> Result<Value> {
    let described = pytext::strip(description).chars().count();
    if described < MIN_DESCRIPTION_CHARS {
        return Ok(refusal(format!(
            "description is required: a milestone is the prompt the work orders under it answer \
             to, so it must say what it is for (at least {MIN_DESCRIPTION_CHARS} characters; got \
             {described})."
        )));
    }
    let conn = open(env)?;
    let milestone_id = env.new_id();
    let now = env.now();
    let known: Option<String> = conn
        .query_row(
            "SELECT project_id FROM business_projects WHERE project_id = ?",
            [project_id],
            |r| r.get(0),
        )
        .optional()?;
    if known.is_none() {
        return Ok(refusal(format!("Project not found: {project_id}")));
    }
    drop(conn);
    // Python swallows a failed write and a failed tick.
    let _ = emit_sdlc(
        env,
        "milestone.created",
        object(vec![
            ("title", json!(title)),
            ("description", json!(description)),
            ("order_index", json!(order_index)),
            ("status", json!("pending")),
        ]),
        &[
            ("project_id", json!(project_id)),
            ("milestone_id", json!(milestone_id)),
        ],
        &now,
    );
    emit::sync_tick(env);
    Ok(object(vec![
        ("ok", json!(true)),
        ("milestone_id", json!(milestone_id)),
        ("project_id", json!(project_id)),
        ("title", json!(title)),
        ("status", json!("pending")),
    ]))
}

/// What `ds milestone create` prints after the document: the next step.
pub fn create_hint(project_id: &str, milestone_id: &str) -> String {
    let short: String = milestone_id.chars().take(8).collect();
    format!(
        "\nMilestone created: {short}\nA milestone should carry MORE THAN ONE work order. Add \
         them with:\n  ds work-order create {project_id} --milestone {milestone_id} --title ..."
    )
}

/// `list_milestones`.
pub fn list_milestones(env: &Env, project_id: &str) -> Result<Value> {
    let conn = open(env)?;
    let found = crate::common::rows(
        &conn,
        "SELECT milestone_id, title, status FROM business_milestones \
         WHERE project_id = ? ORDER BY created_at ASC",
        [project_id],
    )?;
    let mut milestones = Vec::new();
    for row in found {
        let id = row["milestone_id"].as_str().unwrap_or("").to_string();
        let count: i64 = conn.query_row(
            "SELECT COUNT(*) FROM business_work_orders WHERE milestone_id = ?",
            [&id],
            |r| r.get(0),
        )?;
        milestones.push(object(vec![
            (
                "milestone_id",
                json!(id.chars().take(8).collect::<String>()),
            ),
            ("milestone_id_full", json!(id)),
            ("title", row["title"].clone()),
            ("status", row["status"].clone()),
            ("work_order_count", json!(count)),
            ("depends_on", Value::Null),
        ]));
    }
    Ok(object(vec![
        ("ok", json!(true)),
        ("milestones", Value::Array(milestones)),
    ]))
}

type MilestoneRow = (Option<String>, Option<String>, Option<String>);

fn read_milestone(conn: &rusqlite::Connection, milestone_id: &str) -> Result<Option<MilestoneRow>> {
    Ok(conn
        .query_row(
            "SELECT project_id, title, status FROM business_milestones WHERE milestone_id = ?",
            [milestone_id],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .optional()?)
}

fn opt(v: &Option<String>) -> Value {
    v.as_ref().map(|s| json!(s)).unwrap_or(Value::Null)
}

/// `_emit` of the operator doors: the event carries its own timestamp. `Some(error)` is the
/// text Python reports as `event_write_error`.
fn emit_operator(
    env: &Env,
    event_type: &str,
    payload: Value,
    project_id: &Option<String>,
    milestone_id: &str,
    at: &str,
) -> Option<String> {
    emit_sdlc(
        env,
        event_type,
        payload,
        &[
            ("project_id", opt(project_id)),
            ("milestone_id", json!(milestone_id)),
        ],
        at,
    )
    .err()
    .map(|e| crate::common::exc_message(&e))
}

/// `close_on_operator_message`: close from any non-terminal status; open work orders stay as
/// they are. The event is spooled and not projected.
pub fn close_on_operator_message(
    env: &Env,
    milestone_id: &str,
    operator_message: &str,
) -> Result<Value> {
    let words = pytext::strip(operator_message);
    if words.is_empty() {
        return Ok(refusal(
            "Closing a milestone needs the operator's own message.",
        ));
    }
    let conn = open(env)?;
    let now = env.now();
    let tx = conn.unchecked_transaction()?;
    let Some((project_id, title, current)) = read_milestone(&tx, milestone_id)? else {
        return Ok(refusal(format!("Milestone not found: {milestone_id}")));
    };
    if current.as_deref() == Some(COMPLETE)
        || ABANDONED.contains(&current.as_deref().unwrap_or("\u{0}"))
    {
        return Ok(object(vec![
            ("ok", json!(false)),
            (
                "error",
                json!(format!(
                    "Milestone {milestone_id} is already {}.",
                    py_str(&current)
                )),
            ),
            ("status", opt(&current)),
        ]));
    }
    let open_count: i64 = tx.query_row(
        "SELECT COUNT(*) FROM business_work_orders WHERE milestone_id = ? \
         AND status NOT IN ('closed', 'cancelled', 'deleted')",
        [milestone_id],
        |r| r.get(0),
    )?;
    let updated = tx.execute(
        "UPDATE business_milestones SET status = ?, updated_at = ? \
         WHERE milestone_id = ? AND status = ?",
        rusqlite::params![COMPLETE, now, milestone_id, current],
    )?;
    tx.commit()?;
    drop(conn);
    if updated != 1 {
        return Ok(refusal(format!(
            "Milestone {milestone_id} changed while it was closing."
        )));
    }
    let payload = object(vec![
        ("milestone_id", json!(milestone_id)),
        ("title", opt(&title)),
        ("project_id", opt(&project_id)),
        ("forced", json!(false)),
        ("operator_message", json!(words)),
        ("from_status", opt(&current)),
        ("recorded_at", json!(now)),
    ]);
    let error = emit_operator(
        env,
        "milestone.completed",
        payload,
        &project_id,
        milestone_id,
        &now,
    );
    let mut result = object(vec![
        ("ok", json!(error.is_none())),
        ("milestone_id", json!(milestone_id)),
        ("title", opt(&title)),
        ("project_id", opt(&project_id)),
        ("status", json!(COMPLETE)),
        ("forced", json!(false)),
        ("operator_message", json!(words)),
        ("from_status", opt(&current)),
        ("work_orders_left_open", json!(open_count)),
        ("graders_convened", json!(false)),
    ]);
    if let (Some(e), Value::Object(m)) = (error, &mut result) {
        m.insert("event_write_error".into(), json!(e));
    }
    Ok(result)
}

/// `str(x)` of a nullable text value.
fn py_str(v: &Option<String>) -> String {
    v.clone().unwrap_or_else(|| "None".into())
}

/// `delete_milestone`, for a milestone with no work orders to delete first.
pub fn delete_milestone(env: &Env, milestone_id: &str, reason: &str) -> Result<Value> {
    let words = pytext::strip(reason);
    if words.is_empty() {
        return Ok(refusal("Deleting a milestone needs the operator's reason."));
    }
    let conn = open(env)?;
    let Some((project_id, title, current)) = read_milestone(&conn, milestone_id)? else {
        return Ok(refusal(format!("Milestone not found: {milestone_id}")));
    };
    if ABANDONED.contains(&current.as_deref().unwrap_or("\u{0}")) {
        return Ok(object(vec![
            ("ok", json!(false)),
            (
                "error",
                json!(format!("Milestone {milestone_id} is already deleted.")),
            ),
            ("status", opt(&current)),
        ]));
    }
    let pending: Vec<Value> = rows_json(
        &conn,
        "SELECT work_order_id FROM business_work_orders \
         WHERE milestone_id = ? AND status != 'deleted'",
        [milestone_id],
    )?;
    if !pending.is_empty() {
        return Err(DoorError::Refused(format!(
            "milestone {milestone_id} still has {} work order(s); deleting them goes through the \
             work-order delete door, which is not ported (run the Python `ds`)",
            pending.len()
        )));
    }
    let now = env.now();
    let updated = conn.execute(
        "UPDATE business_milestones SET status = 'deleted', updated_at = ? \
         WHERE milestone_id = ? AND status = ?",
        rusqlite::params![now, milestone_id, current],
    )?;
    drop(conn);
    if updated != 1 {
        return Ok(refusal(format!(
            "Milestone {milestone_id} changed while it was deleting."
        )));
    }
    let payload = object(vec![
        ("milestone_id", json!(milestone_id)),
        ("project_id", opt(&project_id)),
        ("title", opt(&title)),
        ("reason", json!(words)),
        ("from_status", opt(&current)),
        ("deletion_context", json!("operator")),
        ("recorded_at", json!(now)),
    ]);
    let error = emit_operator(
        env,
        "milestone.deleted",
        payload,
        &project_id,
        milestone_id,
        &now,
    );
    let mut result = object(vec![
        ("ok", json!(error.is_none())),
        ("milestone_id", json!(milestone_id)),
        ("title", opt(&title)),
        ("project_id", opt(&project_id)),
        ("status", json!("deleted")),
        ("reason", json!(words)),
        ("from_status", opt(&current)),
        ("work_orders_deleted", json!([])),
    ]);
    if let (Some(e), Value::Object(m)) = (error, &mut result) {
        m.insert("event_write_error".into(), json!(e));
    }
    Ok(result)
}
