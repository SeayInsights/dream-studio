//! `ds task set-active | active | clear-active` (`core/sdlc/active_task.py`,
//! `core/runtime_state.py`, `interfaces/cli/commands/task.py`): the operator's active-task
//! pointer, a JSON row in `ds_config` under `runtime.active_task`.
//!
//! These doors emit no event; they write the row directly. Python falls back to a JSON file
//! (`<home>/state/active_task.json`, or the path `DS_ACTIVE_TASK_PATH` names) when `ds_config` is
//! absent or the override is set. This port does not carry the file path: it declines, before
//! writing, whenever that fallback would be taken, and the CLI layer declines on the override.
//!
//! `ds task list` is not ported: it is `ds work-order tasks`, which is a work-order read.

use rusqlite::{Connection, OptionalExtension};
use serde_json::{json, Value};

use crate::common::{object, refusal};
use crate::{open, DoorError, Env, Result};

const KEY: &str = "runtime.active_task";
const FIELDS: [&str; 5] = [
    "task_id",
    "work_order_id",
    "milestone_id",
    "project_id",
    "set_at",
];

fn has_ds_config(conn: &Connection) -> Result<bool> {
    Ok(conn
        .query_row(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ds_config'",
            [],
            |_| Ok(()),
        )
        .optional()?
        .is_some())
}

/// The file Python falls back to when the authority row is not used.
fn legacy_file(env: &Env) -> std::path::PathBuf {
    env.db
        .parent()
        .map(|p| p.join("active_task.json"))
        .unwrap_or_default()
}

fn refuse_without_table(conn: &Connection) -> Result<()> {
    if !has_ds_config(conn)? {
        return Err(DoorError::Refused(
            "ds_config is absent, so Python would keep the active task in a JSON file; that \
             path is not ported (run the Python `ds`)"
                .into(),
        ));
    }
    Ok(())
}

/// What `ds task set-active` prints: the context, or the refusal (which goes to stderr).
pub struct SetActive {
    pub doc: Value,
    pub ok: bool,
}

/// `set_active_task`.
pub fn set_active_task(env: &Env, task_id: &str) -> Result<SetActive> {
    let conn = open(env)?;
    refuse_without_table(&conn)?;
    // Both columns are NOT NULL in the schema, so Python's "no parent work order" refusal cannot
    // be reached on an authority at the head schema.
    let found: Option<(String, String, Option<String>)> = conn
        .query_row(
            "SELECT t.work_order_id, t.project_id, wo.milestone_id FROM business_tasks t \
             LEFT JOIN business_work_orders wo ON t.work_order_id = wo.work_order_id \
             WHERE t.task_id = ?",
            [task_id],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .optional()?;
    let Some((work_order_id, project_id, milestone_id)) = found else {
        return Ok(SetActive {
            doc: refusal(format!("Task not found: {task_id}")),
            ok: false,
        });
    };
    let ctx = object(vec![
        ("task_id", json!(task_id)),
        ("work_order_id", json!(work_order_id)),
        ("milestone_id", json!(milestone_id.unwrap_or_default())),
        ("project_id", json!(project_id)),
        ("set_at", json!(env.now())),
    ]);
    conn.execute(
        "INSERT INTO ds_config (key, value, updated_at) VALUES (?, ?, ?) \
         ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        rusqlite::params![KEY, crate::pyfmt::dumps_compact(&ctx), env.now()],
    )?;
    Ok(SetActive { doc: ctx, ok: true })
}

/// `get_active_task` as `ds task active` prints it.
pub fn active_task(env: &Env) -> Result<Value> {
    let conn = open(env)?;
    let stored: Option<String> = if has_ds_config(&conn)? {
        conn.query_row("SELECT value FROM ds_config WHERE key = ?", [KEY], |r| {
            r.get(0)
        })
        .optional()?
    } else {
        None
    };
    // A stored value that is not a JSON object reads as absent, as `db_read_runtime_state`.
    let data = stored
        .and_then(|text| serde_json::from_str::<Value>(&text).ok())
        .filter(Value::is_object);
    let Some(data) = data else {
        if legacy_file(env).exists() {
            return Err(DoorError::Refused(
                "an active_task.json file exists; reading it is not ported (run the Python `ds`)"
                    .into(),
            ));
        }
        return Ok(none_active());
    };
    let Value::Object(m) = &data else {
        unreachable!("filtered to objects");
    };
    // `ActiveTaskContext(**data)`: exactly its five fields, or it reads as no task.
    if m.len() != FIELDS.len() || !FIELDS.iter().all(|f| m.contains_key(*f)) {
        return Ok(none_active());
    }
    if !FIELDS.iter().all(|f| m[*f].is_string()) {
        return Err(DoorError::Refused(
            "a stored active task with a value that is not text".into(),
        ));
    }
    let ctx = object(FIELDS.iter().map(|f| (*f, m[*f].clone())).collect());
    Ok(object(vec![("active_task", ctx)]))
}

fn none_active() -> Value {
    object(vec![
        ("active_task", Value::Null),
        ("message", json!("no active task")),
    ])
}

/// `clear_active_task` as `ds task clear-active` prints it.
pub fn clear_active_task(env: &Env) -> Result<Value> {
    let conn = open(env)?;
    if legacy_file(env).exists() {
        return Err(DoorError::Refused(
            "an active_task.json file exists; Python removes it too (run the Python `ds`)".into(),
        ));
    }
    let removed = if has_ds_config(&conn)? {
        conn.execute("DELETE FROM ds_config WHERE key = ?", [KEY])? > 0
    } else {
        false
    };
    Ok(object(vec![
        ("ok", json!(true)),
        ("cleared", json!(removed)),
    ]))
}
