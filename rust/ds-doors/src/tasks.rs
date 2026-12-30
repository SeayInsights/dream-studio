//! `ds work-order task-start` and `task-done` (`core/work_orders/mutations.py`:
//! `start_task`, `mark_task_done`).

use rusqlite::{Connection, OptionalExtension};
use serde_json::{json, Map, Value};

use crate::emit::{self, authored_trace};
use crate::{boundary, open, roots, sqlite_exc_text, DoorError, Env, Result};

const DONE: &[&str] = &["complete", "done"];
const ABANDONED: &[&str] = &["cancelled", "deleted"];

struct TaskRow {
    work_order_id: Option<String>,
    title: Option<String>,
    status: Option<String>,
    project_id: Option<String>,
    milestone_id: Option<String>,
}

fn read_task(conn: &Connection, task_id: &str) -> Result<Option<TaskRow>> {
    Ok(conn
        .query_row(
            "SELECT t.task_id, t.work_order_id, t.title, t.status, t.project_id, wo.milestone_id \
             FROM business_tasks t \
             LEFT JOIN business_work_orders wo ON t.work_order_id = wo.work_order_id \
             WHERE t.task_id = ?",
            [task_id],
            |r| {
                Ok(TaskRow {
                    work_order_id: r.get(1)?,
                    title: r.get(2)?,
                    status: r.get(3)?,
                    project_id: r.get(4)?,
                    milestone_id: r.get(5)?,
                })
            },
        )
        .optional()?)
}

fn opt(v: &Option<String>) -> Value {
    v.as_ref().map(|s| json!(s)).unwrap_or(Value::Null)
}

/// A work order bound to a checkout is resolved against git history by Python; this port does
/// not do that, so the door says so before it has written anything.
fn refuse_if_bound(env: &Env, work_order_id: &str) -> Result<()> {
    if roots::resolve(&env.db, work_order_id).bound {
        return Err(DoorError::Refused(format!(
            "work order {work_order_id} is bound to a checkout; resolving a bound checkout is \
             not ported (run the Python `ds`)"
        )));
    }
    Ok(())
}

/// `start_task`: move a task from `created` to `in_progress` and emit `task.started`.
pub fn start_task(
    env: &Env,
    work_order_id: &str,
    task_id: &str,
    actor: Option<&str>,
) -> Result<Value> {
    crate::refuse_inside_a_launched_run("task-start")?;
    let now = env.now();
    let conn = open(env)?;
    let Some(row) = read_task(&conn, task_id)? else {
        return Ok(json!({"ok": false, "error": format!("Task not found: {task_id}")}));
    };
    if row.work_order_id.as_deref() != Some(work_order_id) {
        let owner = row.work_order_id.as_deref().unwrap_or("None");
        return Ok(json!({"ok": false, "error": format!(
            "Task {task_id} belongs to work order {owner}, not {work_order_id}.")}));
    }
    match row.status.as_deref() {
        Some("complete") => {
            return Ok(
                json!({"ok": false, "error": format!("Task {task_id} is already complete.")}),
            )
        }
        Some("in_progress") => {
            return Ok(
                json!({"ok": true, "already": true, "task_id": task_id, "title": opt(&row.title)}),
            )
        }
        _ => {}
    }
    conn.execute(
        "UPDATE business_tasks SET status = ?, updated_at = ? WHERE task_id = ?",
        rusqlite::params!["in_progress", now, task_id],
    )?;
    let siblings: i64 = conn.query_row(
        "SELECT COUNT(*) FROM business_tasks \
         WHERE work_order_id = ? AND status = 'in_progress' AND task_id != ?",
        rusqlite::params![work_order_id, task_id],
        |r| r.get(0),
    )?;
    drop(conn);

    let trace = authored_trace(
        &[
            ("project_id", opt(&row.project_id)),
            ("milestone_id", opt(&row.milestone_id)),
            ("work_order_id", json!(work_order_id)),
            ("task_id", json!(task_id)),
        ],
        actor,
    );
    let env_doc = emit::envelope(
        env,
        "task.started",
        json!({"task_id": task_id, "work_order_id": work_order_id}),
        "info",
        trace,
        &now,
    );
    let event_write_error = emit::spool_event(env, &env_doc).err();

    let mut out = Map::new();
    out.insert("ok".into(), json!(true));
    out.insert("task_id".into(), json!(task_id));
    out.insert("title".into(), opt(&row.title));
    out.insert("status".into(), json!("in_progress"));
    out.insert("work_order_id".into(), json!(work_order_id));
    out.insert("siblings_in_progress".into(), json!(siblings));
    if let Some(e) = event_write_error {
        out.insert("event_write_error".into(), json!(e));
    }
    Ok(Value::Object(out))
}

fn is_open(status: &Option<String>) -> bool {
    match status.as_deref() {
        Some(s) => !DONE.contains(&s) && !ABANDONED.contains(&s),
        None => true,
    }
}

/// `clear_active_task` when the pointer names this task: the `runtime.active_task` row of
/// `ds_config`. The legacy JSON file Python also removes is not handled (see the README).
fn clear_active_task(conn: &Connection, task_id: &str) {
    let Ok(Some(value)) = conn
        .query_row(
            "SELECT value FROM ds_config WHERE key = 'runtime.active_task'",
            [],
            |r| r.get::<_, Option<String>>(0),
        )
        .optional()
    else {
        return;
    };
    let Some(Ok(Value::Object(data))) = value.map(|v| serde_json::from_str::<Value>(&v)) else {
        return;
    };
    const KEYS: [&str; 5] = [
        "task_id",
        "work_order_id",
        "milestone_id",
        "project_id",
        "set_at",
    ];
    if data.len() != KEYS.len() || !KEYS.iter().all(|k| data.contains_key(*k)) {
        return;
    }
    if data.get("task_id").and_then(Value::as_str) == Some(task_id) {
        let _ = conn.execute(
            "DELETE FROM ds_config WHERE key = 'runtime.active_task'",
            [],
        );
    }
}

/// `mark_task_done`: emit `task.completed`, project it, and report the status the authority
/// holds (not the one that was asked for).
pub fn mark_task_done(
    env: &Env,
    work_order_id: &str,
    task_id: &str,
    actor: Option<&str>,
) -> Result<Value> {
    crate::refuse_inside_a_launched_run("task-done")?;
    let conn = open(env)?;
    let Some(row) = read_task(&conn, task_id)? else {
        return Ok(json!({"ok": false, "error": format!("Task not found: {task_id}")}));
    };
    if row.work_order_id.as_deref() != Some(work_order_id) {
        return Ok(json!({"ok": false, "error": format!(
            "Task {task_id} does not belong to work order {work_order_id}")}));
    }
    refuse_if_bound(env, work_order_id)?;
    let now = env.now();

    let settled: Vec<&str> = DONE.iter().chain(ABANDONED).copied().collect();
    let placeholders = vec!["?"; settled.len()].join(",");
    let mut remaining: i64 = {
        let mut params: Vec<&dyn rusqlite::ToSql> = vec![&work_order_id];
        params.extend(settled.iter().map(|s| s as &dyn rusqlite::ToSql));
        conn.query_row(
            &format!(
                "SELECT COUNT(*) FROM business_tasks \
                 WHERE work_order_id = ? AND status NOT IN ({placeholders})"
            ),
            params.as_slice(),
            |r| r.get(0),
        )?
    };
    if is_open(&row.status) {
        remaining -= 1;
    }
    let task_index: i64 = conn.query_row(
        "SELECT COUNT(*) FROM business_tasks WHERE work_order_id = ? AND created_at <= (\
         SELECT created_at FROM business_tasks WHERE task_id = ?)",
        rusqlite::params![work_order_id, task_id],
        |r| r.get::<_, i64>(0),
    )? - 1;
    drop(conn);

    let trace = authored_trace(
        &[
            ("project_id", opt(&row.project_id)),
            ("milestone_id", opt(&row.milestone_id)),
            ("work_order_id", json!(work_order_id)),
            ("task_id", json!(task_id)),
        ],
        actor,
    );
    let doc = emit::envelope(
        env,
        "task.completed",
        json!({"task_id": task_id, "work_order_id": work_order_id, "tasks_remaining": remaining}),
        "info",
        trace,
        &now,
    );
    let completed_event_id = doc["event_id"].as_str().map(String::from);
    let event_write_error = emit::spool_event(env, &doc).err();

    emit::sync_tick(env);

    if let Ok(conn) = open(env) {
        clear_active_task(&conn, task_id);
    }

    // The status the authority holds, and whether the event is stuck in the projection.
    let mut observed_status: Option<String> = None;
    let mut read_back_error: Option<String> = None;
    let mut projection_stalled = false;
    let read_back = |status_out: &mut Option<String>| -> rusqlite::Result<bool> {
        let conn = open(env).map_err(|e| match e {
            DoorError::Sqlite(e) => e,
            _ => rusqlite::Error::InvalidQuery,
        })?;
        *status_out = conn
            .query_row(
                "SELECT status FROM business_tasks WHERE task_id = ?",
                [task_id],
                |r| r.get::<_, Option<String>>(0),
            )
            .optional()?
            .flatten();
        let mut stalled = false;
        if let Some(id) = &completed_event_id {
            stalled = conn
                .query_row(
                    "SELECT 1 FROM projection_dead_letter WHERE event_id = ? AND status = \
                     'active' LIMIT 1",
                    [id],
                    |_| Ok(()),
                )
                .optional()?
                .is_some()
                || conn
                    .query_row(
                        "SELECT 1 FROM projection_retry_queue WHERE event_id = ? LIMIT 1",
                        [id],
                        |_| Ok(()),
                    )
                    .optional()?
                    .is_some();
        }
        Ok(stalled)
    };
    match read_back(&mut observed_status) {
        Ok(stalled) => projection_stalled = stalled,
        Err(e) => read_back_error = Some(sqlite_exc_text(&e)),
    }
    let recorded = observed_status
        .as_deref()
        .map(|s| DONE.contains(&s))
        .unwrap_or(false);

    let ok = event_write_error.is_none() && (recorded || !projection_stalled);
    let mut result = Map::new();
    result.insert("ok".into(), json!(ok));
    result.insert("task_id".into(), json!(task_id));
    result.insert("work_order_id".into(), json!(work_order_id));
    result.insert("title".into(), opt(&row.title));
    result.insert(
        "status".into(),
        json!(observed_status
            .clone()
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| "unknown".into())),
    );
    result.insert("tasks_remaining".into(), json!(remaining));
    result.insert("task_index".into(), json!(task_index));
    if let Some(e) = &event_write_error {
        result.insert("event_write_error".into(), json!(e));
    }
    if let Some(e) = &read_back_error {
        result.insert("read_back_error".into(), json!(e));
    }
    let shown = observed_status
        .clone()
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "no row".into());
    if !recorded && ok {
        result.insert("read_model_pending".into(), json!(true));
        result.insert(
            "note".into(),
            json!(format!(
                "task.completed was recorded, but business_tasks still reports {shown}. The \
                 read model will catch up on the next projection pass; `ds work-order tasks` \
                 reflects it only once it does."
            )),
        );
    }
    if !ok {
        let tail = if projection_stalled {
            " Its task.completed event is stuck in the projection -- see `ds projection \
             dead-letter list`."
        } else {
            " The task.completed event could not be written."
        };
        result.insert(
            "error".into(),
            json!(format!(
                "Task {task_id} was NOT recorded as done: business_tasks reports {shown}.{tail}"
            )),
        );
    }
    if ok && remaining == 0 {
        result.insert("all_tasks_complete".into(), json!(true));
        result.insert(
            "suggested_action".into(),
            json!(format!(
                "All tasks complete. Close work order: ds work-order close {work_order_id}"
            )),
        );
    }

    // Bookkeeping that rides on every task-done: who owns which commits.
    let root = roots::resolve_project_root(&env.db, work_order_id);
    match boundary::record_ownership(env, work_order_id, root.as_deref(), &now) {
        Ok(owned) if !owned.is_empty() => {
            result.insert("commits_recorded".into(), json!(owned.len()));
        }
        Ok(_) => {}
        Err(text) => {
            result.insert("commit_ownership_error".into(), json!(text));
        }
    }

    // Pin the boundary when the LAST task is done.
    if ok && remaining == 0 {
        let root = roots::resolve_project_root(&env.db, work_order_id);
        let b = boundary::record_end(env, work_order_id, root.as_deref(), &now);
        let text = |k: &str| b.get(k).and_then(Value::as_str).map(String::from);
        if let Some(end) = b.get("end_commit").filter(|v| boundary::truthy(v)) {
            result.insert("delivery_boundary_end".into(), end.clone());
        } else if let Some(why) = text("end_record_error").or_else(|| text("reason")) {
            result.insert(
                "delivery_boundary_end_error".into(),
                json!(why.chars().take(200).collect::<String>()),
            );
        }
    }
    Ok(Value::Object(result))
}

/// `todowrite_should_emit`: inside Claude Code (`CLAUDE_CODE` set) or with a
/// `.claude/settings.json` in the source root.
fn todowrite_should_emit(source_root: &std::path::Path) -> bool {
    std::env::var("CLAUDE_CODE")
        .map(|v| !v.is_empty())
        .unwrap_or(false)
        || source_root.join(".claude").join("settings.json").is_file()
}

/// The documents `ds work-order task-done` prints, in order: the TodoWrite update (only for an
/// `ok` result, only inside Claude Code), then the result itself.
pub fn task_done_documents(
    result: Value,
    work_order_id: &str,
    source_root: &std::path::Path,
) -> Vec<Value> {
    let mut docs = Vec::new();
    if crate::is_ok(&result) && todowrite_should_emit(source_root) {
        let index = result.get("task_index").cloned().unwrap_or(json!(0));
        let short: String = work_order_id.chars().take(8).collect();
        let index_text = match &index {
            Value::Number(n) => n.to_string(),
            other => other.to_string(),
        };
        docs.push(json!({"todowrite_update": {
            "id": format!("wo-{short}-{index_text}"), "status": "completed"}}));
    }
    docs.push(result);
    docs
}
