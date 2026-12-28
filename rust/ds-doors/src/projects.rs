//! `ds project` (`core/projects/mutations_{register,activation,delete}.py`,
//! `core/projects/queries.py`, `interfaces/cli/commands/project.py`): register, onboard,
//! set-active, deactivate, delete, and the reads list and status.
//!
//! Every mutation is a dual write, as in Python: the row is written directly (so a synchronous
//! caller reads it on return) and the matching event is spooled for the projection. Python does
//! not run the projection tick after set-active, deactivate or delete, so the events stay in the
//! spool; `register` ticks only through the client assignment that ends it.
//!
//! Not ported, left to Python (see `rust/CUTOVER.md`): `start` (it starts the next work order,
//! writes the context artifact and resolves the type registry), `next` (the type registry),
//! `state` and `fit-check` (git, the main-CI probe, the type registry and the milestone fit),
//! `discover` and `bulk-onboard` (the filesystem walk, `gh`, the stack detector), `readiness`
//! (the recorded audits) and `standards` (it reads the checkout's own files).

use std::path::Path;

use ds_authority::pytext;
use rusqlite::{Connection, OptionalExtension};
use serde_json::{json, Value};

use crate::common::{emit_sdlc, has_column, object, refusal, rows_json};
use crate::roots::{py_path_str, resolve_path};
use crate::{clients, gitx, open, pyfmt, DoorError, Env, Result};

const MARKER: &str = ".dream-studio-project";

/// What `_write_project_marker` may do about the marker already in the directory.
enum Existing {
    /// No marker, or one the guard lets be overwritten (unreadable or without an id).
    Free,
    /// A marker naming a project: Python refuses, logs a diagnostic and reports
    /// `marker_written: false`. This port declines instead of logging.
    Taken,
}

fn existing_marker(project_path: &Path) -> Existing {
    let marker = project_path.join(MARKER);
    if !marker.exists() {
        return Existing::Free;
    }
    let Ok(bytes) = std::fs::read(&marker) else {
        return Existing::Free;
    };
    let Ok(text) = String::from_utf8(bytes) else {
        return Existing::Free;
    };
    let raw = text.trim();
    let id = if raw.starts_with('{') {
        match serde_json::from_str::<Value>(raw) {
            Ok(Value::Object(m)) => match m.get("project_id") {
                Some(v) if crate::boundary::truthy(v) => Some(v.clone()),
                _ => raw
                    .lines()
                    .next()
                    .map(|l| json!(pytext::strip(l)))
                    .filter(|v| v != &json!("")),
            },
            // A document that is JSON but not an object: Python's `.get` raises, which its
            // caller does not catch; decline.
            Ok(_) => return Existing::Taken,
            Err(_) => return Existing::Free,
        }
    } else {
        raw.lines()
            .next()
            .map(|l| json!(pytext::strip(l)))
            .filter(|v| v != &json!(""))
    };
    match id {
        Some(_) => Existing::Taken,
        None => Existing::Free,
    }
}

/// `_write_project_marker`: the `.dream-studio-project` JSON the CWD resolver reads. `false`
/// when the write failed (Python swallows it and reports `marker_written: false`).
fn write_marker(project_path: &Path, project_id: &str, name: &str, created_at: &str) -> bool {
    let remote = match gitx::run(
        Some(project_path),
        &["config", "--get", "remote.origin.url"],
        std::time::Duration::from_secs(5),
    ) {
        Ok(out) if out.code == 0 => {
            let url = out.stdout.trim().to_string();
            (!url.is_empty()).then_some(url)
        }
        _ => None,
    };
    let doc = object(vec![
        ("schema_version", json!(1)),
        ("project_id", json!(project_id)),
        ("project_name", json!(name)),
        ("created_at", json!(created_at)),
        (
            "metadata",
            object(vec![
                (
                    "git_remote_url",
                    remote.map(|u| json!(u)).unwrap_or(Value::Null),
                ),
                (
                    "registered_from_path",
                    json!(py_path_str(&resolve_path(project_path))),
                ),
            ]),
        ),
    ]);
    let mut text = pyfmt::dumps_indent2(&doc);
    // `Path.write_text` is a text-mode write: a newline is the platform's.
    if cfg!(windows) {
        text = text.replace('\n', "\r\n");
    }
    std::fs::write(project_path.join(MARKER), text.as_bytes()).is_ok()
}

/// `register_project`, for a directory that exists. `project_path` is already resolved.
pub fn register_project(
    env: &Env,
    name: &str,
    description: &str,
    project_path: &Path,
    client_id: Option<&str>,
) -> Result<Value> {
    let resolved = py_path_str(&resolve_path(project_path));
    let conn = open(env)?;
    let project_id = env.new_id();
    let now = env.now();
    if let Some(row) = conn
        .query_row(
            "SELECT project_id, name, status, created_at FROM business_projects \
             WHERE project_path = ? AND status != 'archived' ORDER BY created_at ASC LIMIT 1",
            [&resolved],
            |r| {
                Ok((
                    r.get::<_, Option<String>>(0)?,
                    r.get::<_, Option<String>>(1)?,
                    r.get::<_, Option<String>>(2)?,
                    r.get::<_, Option<String>>(3)?,
                ))
            },
        )
        .optional()?
    {
        let s = |v: Option<String>| v.map(|x| json!(x)).unwrap_or(Value::Null);
        return Ok(object(vec![
            ("ok", json!(true)),
            ("project_id", s(row.0)),
            ("name", s(row.1)),
            ("status", s(row.2)),
            ("created_at", s(row.3)),
            ("marker_written", json!(false)),
            ("idempotent", json!(true)),
        ]));
    }
    // Python refuses to overwrite a marker that names another project (the new id is always
    // another one), logs a diagnostic and goes on. That log is not ported: decline, before the
    // row is written.
    if matches!(existing_marker(project_path), Existing::Taken) {
        return Err(DoorError::Refused(format!(
            "{} already holds a {MARKER} for a project; Python refuses to overwrite it and logs \
             a diagnostic, which is not ported (run the Python `ds`)",
            py_path_str(project_path)
        )));
    }
    conn.execute(
        "INSERT INTO business_projects \
         (project_id, name, description, status, project_path, created_at, updated_at) \
         VALUES (?, ?, ?, 'active', ?, ?, ?)",
        rusqlite::params![project_id, name, description, resolved, now, now],
    )?;
    let marker_written = write_marker(&resolve_path(project_path), &project_id, name, &now);

    // The creation event is spooled without a tick; Python swallows a failed write.
    let _ = emit_sdlc(
        env,
        "project.created",
        object(vec![
            ("name", json!(name)),
            ("description", json!(description)),
            ("status", json!("active")),
        ]),
        &[("project_id", json!(project_id))],
        &now,
    );

    // The client assignment, when the client layer exists (migration 155). It ticks the
    // projections, which is what makes the new row's `client_id` and the event both land.
    if has_column(&conn, "business_projects", "client_id").unwrap_or(false) {
        let client = client_id
            .filter(|c| !c.is_empty())
            .unwrap_or(clients::DEFAULT_CLIENT_ID);
        let _ = clients::assign_project_client(env, &project_id, client);
    }

    Ok(object(vec![
        ("ok", json!(true)),
        ("project_id", json!(project_id)),
        ("name", json!(name)),
        ("status", json!("active")),
        ("created_at", json!(now)),
        ("marker_written", json!(marker_written)),
    ]))
}

/// The `hint` `ds project register` and `onboard` append on success.
pub fn set_active_hint(project_id: &str) -> String {
    format!("To make this the active project, run: ds project set-active {project_id}")
}

fn status_door(env: &Env, project_id: &str, status: &str, event_type: &str) -> Result<Value> {
    let conn = open(env)?;
    let now = env.now();
    let tx = conn.unchecked_transaction()?;
    let known: Option<String> = tx
        .query_row(
            "SELECT project_id FROM business_projects WHERE project_id = ?",
            [project_id],
            |r| r.get(0),
        )
        .optional()?;
    if known.is_none() {
        return Ok(refusal(format!("Project not found: {project_id}")));
    }
    tx.execute(
        "UPDATE business_projects SET status = ?, updated_at = ? WHERE project_id = ?",
        rusqlite::params![status, now, project_id],
    )?;
    tx.commit()?;
    drop(conn);
    let _ = emit_sdlc(
        env,
        event_type,
        object(vec![("project_id", json!(project_id))]),
        &[("project_id", json!(project_id))],
        &now,
    );
    Ok(object(vec![
        ("ok", json!(true)),
        ("project_id", json!(project_id)),
        ("status", json!(status)),
    ]))
}

/// `set_active_project`: the project is active; another active project stays active.
pub fn set_active_project(env: &Env, project_id: &str) -> Result<Value> {
    status_door(env, project_id, "active", "project.activated")
}

/// `deactivate_project`: the project is paused.
pub fn deactivate_project(env: &Env, project_id: &str) -> Result<Value> {
    status_door(env, project_id, "paused", "project.deactivated")
}

fn count(conn: &Connection, table: &str, project_id: &str) -> Result<i64> {
    Ok(conn.query_row(
        &format!("SELECT COUNT(*) FROM {table} WHERE project_id = ?"),
        [project_id],
        |r| r.get(0),
    )?)
}

/// `delete_project`: cascade through tasks, work orders, milestones and briefs, spool one
/// deletion event for each and one for the project.
pub fn delete_project(env: &Env, project_id: &str, confirm: bool) -> Result<Value> {
    let conn = open(env)?;
    let tx = conn.unchecked_transaction()?;
    let known: Option<String> = tx
        .query_row(
            "SELECT project_id FROM business_projects WHERE project_id = ?",
            [project_id],
            |r| r.get(0),
        )
        .optional()?;
    if known.is_none() {
        return Ok(refusal(format!("Project not found: {project_id}")));
    }
    let wo_count = count(&tx, "business_work_orders", project_id)?;
    let ms_count = count(&tx, "business_milestones", project_id)?;
    let task_count = count(&tx, "business_tasks", project_id)?;
    if (wo_count > 0 || ms_count > 0 || task_count > 0) && !confirm {
        return Ok(object(vec![
            ("ok", json!(false)),
            (
                "error",
                json!(format!(
                    "Project {project_id} has dependents ({task_count} tasks, {wo_count} work \
                     orders, {ms_count} milestones). Pass confirm=True to cascade delete."
                )),
            ),
            ("work_order_count", json!(wo_count)),
            ("milestone_count", json!(ms_count)),
            ("task_count", json!(task_count)),
        ]));
    }
    type TaskRow = (String, Option<String>, Option<String>, Option<String>);
    let task_rows: Vec<TaskRow> = {
        let mut stmt = tx.prepare(
            "SELECT t.task_id, t.work_order_id, t.project_id, wo.milestone_id \
             FROM business_tasks t \
             LEFT JOIN business_work_orders wo ON t.work_order_id = wo.work_order_id \
             WHERE t.project_id = ?",
        )?;
        let r = stmt
            .query_map([project_id], |r| {
                Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?))
            })?
            .collect::<std::result::Result<_, _>>()?;
        r
    };
    let ids = |sql: &str| -> Result<Vec<String>> {
        let mut stmt = tx.prepare(sql)?;
        let r = stmt
            .query_map([project_id], |r| r.get::<_, String>(0))?
            .collect::<std::result::Result<_, _>>()?;
        Ok(r)
    };
    let wo_rows = ids("SELECT work_order_id FROM business_work_orders WHERE project_id = ?")?;
    let milestone_rows = ids("SELECT milestone_id FROM business_milestones WHERE project_id = ?")?;
    let brief_rows =
        ids("SELECT brief_id FROM business_design_briefs WHERE project_id = ?").unwrap_or_default();

    tx.execute(
        "DELETE FROM business_tasks WHERE project_id = ?",
        [project_id],
    )?;
    tx.execute(
        "DELETE FROM business_work_orders WHERE project_id = ?",
        [project_id],
    )?;
    tx.execute(
        "DELETE FROM business_milestones WHERE project_id = ?",
        [project_id],
    )?;
    let _ = tx.execute(
        "DELETE FROM business_design_briefs WHERE project_id = ?",
        [project_id],
    );
    tx.execute(
        "DELETE FROM business_projects WHERE project_id = ?",
        [project_id],
    )?;
    tx.commit()?;
    drop(conn);

    let now = env.now();
    let cascaded = || json!("cascaded_from_project_delete");
    // One try block in Python: the first failed write stops the rest.
    let written = (|| -> std::result::Result<(), String> {
        for (task_id, work_order_id, task_project, milestone_id) in &task_rows {
            let opt = |v: &Option<String>| v.as_ref().map(|s| json!(s)).unwrap_or(Value::Null);
            emit_sdlc(
                env,
                "task.deleted",
                object(vec![
                    ("deletion_context", cascaded()),
                    ("project_id", json!(project_id)),
                ]),
                &[
                    ("project_id", opt(task_project)),
                    ("milestone_id", opt(milestone_id)),
                    ("work_order_id", opt(work_order_id)),
                    ("task_id", json!(task_id)),
                ],
                &now,
            )?;
        }
        for wo in &wo_rows {
            emit_sdlc(
                env,
                "work_order.deleted",
                object(vec![
                    ("work_order_id", json!(wo)),
                    ("project_id", json!(project_id)),
                    ("deletion_context", cascaded()),
                ]),
                &[
                    ("project_id", json!(project_id)),
                    ("work_order_id", json!(wo)),
                ],
                &now,
            )?;
        }
        for ms in &milestone_rows {
            emit_sdlc(
                env,
                "milestone.deleted",
                object(vec![
                    ("milestone_id", json!(ms)),
                    ("project_id", json!(project_id)),
                    ("deletion_context", cascaded()),
                ]),
                &[
                    ("project_id", json!(project_id)),
                    ("milestone_id", json!(ms)),
                ],
                &now,
            )?;
        }
        for brief in &brief_rows {
            emit_sdlc(
                env,
                "design_brief.deleted",
                object(vec![
                    ("brief_id", json!(brief)),
                    ("project_id", json!(project_id)),
                    ("deletion_context", cascaded()),
                ]),
                &[
                    ("project_id", json!(project_id)),
                    ("brief_id", json!(brief)),
                ],
                &now,
            )?;
        }
        emit_sdlc(
            env,
            "project.deleted",
            object(vec![
                ("cascade_milestones", json!(ms_count)),
                ("cascade_work_orders", json!(wo_count)),
                ("cascade_tasks", json!(task_count)),
            ]),
            &[("project_id", json!(project_id))],
            &now,
        )
    })();
    let _ = written;

    Ok(object(vec![
        ("ok", json!(true)),
        ("project_id", json!(project_id)),
        (
            "deleted",
            object(vec![
                ("tasks", json!(task_count)),
                ("work_orders", json!(wo_count)),
                ("milestones", json!(ms_count)),
            ]),
        ),
    ]))
}

/// `get_project_list`.
pub fn list_projects(env: &Env, status_filter: &str, include_deleted: bool) -> Result<Value> {
    let conn = open(env)?;
    let cols = "SELECT project_id, name, description, status, created_at FROM business_projects";
    let rows = if include_deleted {
        rows_json(&conn, &format!("{cols} ORDER BY created_at DESC"), [])?
    } else if status_filter == "all" {
        rows_json(
            &conn,
            &format!("{cols} WHERE status != 'deleted' ORDER BY created_at DESC"),
            [],
        )?
    } else {
        rows_json(
            &conn,
            &format!("{cols} WHERE status = ? ORDER BY created_at DESC"),
            [status_filter],
        )?
    };
    Ok(object(vec![
        ("ok", json!(true)),
        ("projects", Value::Array(rows)),
    ]))
}

/// `projects_for_client`, as `ds project list --client` prints it.
pub fn list_for_client(env: &Env, client_id: &str) -> Result<Value> {
    let conn = open(env)?;
    Ok(object(vec![
        ("ok", json!(true)),
        ("client_id", json!(client_id)),
        (
            "projects",
            Value::Array(clients::projects_for_client(&conn, client_id)?),
        ),
    ]))
}

/// `projects_grouped_by_client`, as `ds project list --by-client` prints it.
pub fn list_by_client(env: &Env) -> Result<Value> {
    let conn = open(env)?;
    let client_expr = if has_column(&conn, "business_projects", "client_id")? {
        "COALESCE(client_id, '(unassigned)')"
    } else {
        "'(unassigned)'"
    };
    let rows = crate::common::rows(
        &conn,
        &format!(
            "SELECT project_id, name, status, {client_expr} AS client_id FROM business_projects \
             WHERE status NOT IN ('deleted') ORDER BY client_id, name"
        ),
        [],
    )?;
    let mut groups = serde_json::Map::new();
    for mut r in rows {
        let client = match r.remove("client_id") {
            Some(Value::String(s)) => s,
            other => {
                return Err(DoorError::Refused(format!(
                    "a client id that is not text: {other:?}"
                )))
            }
        };
        let entry = groups
            .entry(client)
            .or_insert_with(|| Value::Array(Vec::new()));
        if let Value::Array(a) = entry {
            a.push(Value::Object(r));
        }
    }
    Ok(object(vec![
        ("ok", json!(true)),
        ("grouped_by_client", Value::Object(groups)),
    ]))
}

/// `get_project_status`.
pub fn project_status(env: &Env, project_id: &str) -> Result<Value> {
    let conn = open(env)?;
    let proj: Option<(String, Option<String>, Option<String>)> = conn
        .query_row(
            "SELECT project_id, name, status FROM business_projects WHERE project_id = ?",
            [project_id],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .optional()?;
    let Some((id, name, status)) = proj else {
        return Ok(refusal(format!("Project not found: {project_id}")));
    };
    let n = |sql: &str| -> Result<i64> { Ok(conn.query_row(sql, [project_id], |r| r.get(0))?) };
    let milestones = n("SELECT COUNT(*) FROM business_milestones WHERE project_id = ?")?;
    let work_orders = n("SELECT COUNT(*) FROM business_work_orders WHERE project_id = ?")?;
    let open_work_orders =
        n("SELECT COUNT(*) FROM business_work_orders WHERE project_id = ? AND status = 'created'")?;
    let s = |v: Option<String>| v.map(|x| json!(x)).unwrap_or(Value::Null);
    Ok(object(vec![
        ("ok", json!(true)),
        ("project_id", json!(id)),
        ("name", s(name)),
        ("status", s(status)),
        ("milestone_count", json!(milestones)),
        ("work_order_count", json!(work_orders)),
        ("open_work_order_count", json!(open_work_orders)),
    ]))
}
