//! `TaskProjection`: `business_tasks` from `task.*` events
//! (`core/projections/task_projection.py`), with the project-key resolution of
//! `core/projects/attribution.py`.

use rusqlite::types::Value as Sql;
use rusqlite::{params_from_iter, Connection, OptionalExtension};
use serde_json::{Map, Value};

use crate::common::{
    already_processed, bind, id_text, opt_text, py_or, required_text, text, truthy,
};
use crate::error::{AuthorityError, Result};

const TABLE: &str = "business_tasks";
const SKELETON_TITLE: &str = "(pending)";
const DONE_OR_ABANDONED: [&str; 4] = ["complete", "done", "cancelled", "deleted"];

/// `_slugify`: lower-case, runs of whitespace and underscores to one hyphen, drop everything
/// but `[a-z0-9-]`, collapse hyphen runs, trim hyphens.
fn slugify(s: &str) -> String {
    // Python's `\s` on text also matches the information separators U+001C..U+001F.
    let is_space = |c: char| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c);
    let lowered = s.to_lowercase();
    let trimmed = lowered.trim_matches(is_space);
    let mut out = String::new();
    let mut run = false;
    for c in trimmed.chars() {
        if is_space(c) || c == '_' {
            if !run {
                out.push('-');
            }
            run = true;
        } else {
            run = false;
            out.push(c);
        }
    }
    let kept: String = out
        .chars()
        .filter(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == '-')
        .collect();
    let mut collapsed = String::new();
    for c in kept.chars() {
        if !(c == '-' && collapsed.ends_with('-')) {
            collapsed.push(c);
        }
    }
    collapsed.trim_matches('-').to_string()
}

/// `Path(p).name`: the last path component, with separators the host's `pathlib` honours.
fn path_name(p: &str) -> String {
    let seps: &[char] = if cfg!(windows) { &['/', '\\'] } else { &['/'] };
    let last = p
        .split(seps)
        .filter(|c| !c.is_empty() && *c != ".")
        .next_back()
        .unwrap_or("");
    // A bare Windows drive such as `C:` has no name.
    if cfg!(windows) && last.len() == 2 && last.ends_with(':') {
        return String::new();
    }
    last.to_string()
}

/// `resolve_project_uuid`: a registered project for a free-text key, or `None`.
fn resolve_project_uuid(key: &str, conn: &Connection) -> Option<String> {
    if key.trim().is_empty() {
        return None;
    }
    let key = key.trim();
    let key_slug = slugify(key);
    let mut stmt = conn
        .prepare("SELECT project_id, name, project_path FROM business_projects")
        .ok()?;
    let rows = stmt
        .query_map([], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, Option<String>>(1)?,
                r.get::<_, Option<String>>(2)?,
            ))
        })
        .ok()?;
    for row in rows {
        let (project_id, name, project_path) = row.ok()?;
        if let Some(name) = name.filter(|n| !n.is_empty()) {
            if name.trim() == key || slugify(&name) == key_slug {
                return Some(project_id);
            }
        }
        if let Some(path) = project_path.filter(|p| !p.is_empty()) {
            let base = path_name(&path);
            if !base.is_empty() && (base == key || slugify(&base) == key_slug) {
                return Some(project_id);
            }
        }
    }
    None
}

/// `_resolve_project_id`: a registered project for an event's key, or the key unchanged.
fn resolve_project_id(
    conn: &Connection,
    project_id: Option<String>,
    work_order_id: Option<&str>,
) -> Option<String> {
    let key = project_id.clone().filter(|s| !s.is_empty())?;
    let registered = conn
        .query_row(
            "SELECT 1 FROM business_projects WHERE project_id = ? LIMIT 1",
            [&key],
            |_| Ok(()),
        )
        .optional();
    match registered {
        Ok(Some(())) => return Some(key),
        Ok(None) => {}
        // A failed lookup must not decide attribution.
        Err(_) => return project_id,
    }
    if let Some(resolved) = resolve_project_uuid(&key, conn) {
        return Some(resolved);
    }
    if let Some(wo) = work_order_id.filter(|s| !s.is_empty()) {
        let from_wo: std::result::Result<Option<Option<String>>, _> = conn
            .query_row(
                "SELECT w.project_id FROM business_work_orders w \
                 JOIN business_projects p ON w.project_id = p.project_id \
                 WHERE w.work_order_id = ? LIMIT 1",
                [wo],
                |r| r.get(0),
            )
            .optional();
        if let Ok(Some(Some(found))) = from_wo {
            if !found.is_empty() {
                return Some(found);
            }
        }
    }
    project_id
}

fn nonblank_str(v: &Value) -> bool {
    matches!(v, Value::String(s) if !s.trim().is_empty())
}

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

    let task_id = py_or(event.get("task_id"), trace.get("task_id"));
    let Some(task_id) = id_text("task_id", &task_id)?.filter(|s| !s.is_empty()) else {
        return Ok(0);
    };
    let work_order_id = id_text(
        "work_order_id",
        &py_or(event.get("work_order_id"), trace.get("work_order_id")),
    )?;
    let project_id = id_text(
        "project_id",
        &py_or(event.get("project_id"), trace.get("project_id")),
    )?;
    let project_id = resolve_project_id(conn, project_id, work_order_id.as_deref());
    let tid = task_id.as_str();

    if event_type == "task.created" {
        let title = match payload.get("title") {
            Some(v) if truthy(v) => v.clone(),
            _ => Value::String(SKELETON_TITLE.into()),
        };
        let get = |k: &str| payload.get(k).unwrap_or(&Value::Null);
        let title = bind("title", &title)?;
        let description = bind("description", get("description"))?;
        let ac = bind("acceptance_criteria", get("acceptance_criteria"))?;
        conn.execute(
            &format!(
                "INSERT OR IGNORE INTO {TABLE} \
                 (task_id, work_order_id, project_id, title, description, acceptance_criteria, \
                  status, created_at, updated_at, source_event_id, last_event_id) \
                 VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)"
            ),
            params_from_iter([
                text(tid),
                opt_text(work_order_id.as_deref()),
                opt_text(project_id.as_deref()),
                title.clone(),
                description.clone(),
                ac.clone(),
                text(ts),
                text(now),
                text(event_id),
                text(event_id),
            ]),
        )?;
        conn.execute(
            &format!(
                "UPDATE {TABLE} SET \
                   work_order_id = COALESCE(work_order_id, ?), \
                   project_id = COALESCE(project_id, ?), \
                   title = CASE WHEN title = ? THEN ? ELSE COALESCE(title, ?) END, \
                   description = COALESCE(description, ?), \
                   acceptance_criteria = COALESCE(acceptance_criteria, ?), \
                   created_at = COALESCE(created_at, ?), \
                   source_event_id = COALESCE(source_event_id, ?), \
                   updated_at = ? \
                 WHERE task_id = ?"
            ),
            params_from_iter([
                opt_text(work_order_id.as_deref()),
                opt_text(project_id.as_deref()),
                text(SKELETON_TITLE),
                title.clone(),
                title,
                description,
                ac,
                text(ts),
                text(event_id),
                text(now),
                text(tid),
            ]),
        )?;
        return Ok(1);
    }

    conn.execute(
        &format!(
            "INSERT OR IGNORE INTO {TABLE} \
             (task_id, work_order_id, project_id, title, status, created_at, updated_at) \
             VALUES (?, ?, ?, ?, 'pending', ?, ?)"
        ),
        params_from_iter([
            text(tid),
            opt_text(work_order_id.as_deref()),
            opt_text(project_id.as_deref()),
            text(SKELETON_TITLE),
            text(now),
            text(now),
        ]),
    )?;

    let set_status = |status: &str, guarded: bool| -> Result<usize> {
        let mut sql = format!(
            "UPDATE {TABLE} SET status = ?, updated_at = ?, last_event_id = ? WHERE task_id = ?"
        );
        let mut params = vec![text(status), text(now), text(event_id), text(tid)];
        if guarded {
            sql.push_str(&format!(
                " AND status NOT IN ({})",
                vec!["?"; DONE_OR_ABANDONED.len()].join(",")
            ));
            params.extend(DONE_OR_ABANDONED.iter().map(|s| text(s)));
        }
        conn.execute(&sql, params_from_iter(params))?;
        Ok(1)
    };

    match event_type {
        // The only backward move: a late `task.started` must not reopen a finished task.
        "task.started" => set_status("in_progress", true),
        "task.completed" => set_status("complete", false),
        "task.cancelled" => set_status("cancelled", false),
        "task.deleted" => set_status("deleted", false),
        "task.ac_repointed" => {
            let ac = payload.get("acceptance_criteria").filter(|v| !v.is_null());
            let title = payload.get("title").filter(|v| !v.is_null());
            let desc = payload.get("description").filter(|v| !v.is_null());
            if [ac, title, desc].iter().flatten().any(|v| !nonblank_str(v)) {
                return Ok(0);
            }
            if ac.is_none() && title.is_none() && desc.is_none() {
                return Ok(0);
            }
            let sql_of = |v: Option<&Value>| -> Sql {
                v.and_then(Value::as_str).map(text).unwrap_or(Sql::Null)
            };
            conn.execute(
                &format!(
                    "UPDATE {TABLE} SET acceptance_criteria = COALESCE(?, acceptance_criteria), \
                     title = COALESCE(?, title), description = COALESCE(?, description), \
                     source_event_id = ?, updated_at = ? WHERE task_id = ?"
                ),
                params_from_iter([
                    sql_of(ac),
                    sql_of(title),
                    sql_of(desc),
                    text(event_id),
                    text(now),
                    text(tid),
                ]),
            )?;
            Ok(1)
        }
        _ => Ok(0),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn slugs_follow_the_python_rules() {
        assert_eq!(slugify("Dream Studio Clean"), "dream-studio-clean");
        assert_eq!(slugify("  a__b  c "), "a-b-c");
        assert_eq!(slugify("--x--y--"), "x-y");
        assert_eq!(slugify("Ünï!code"), "ncode");
        assert_eq!(slugify(""), "");
    }

    #[test]
    fn path_names_ignore_trailing_separators() {
        assert_eq!(path_name("/home/u/Alpha_Project"), "Alpha_Project");
        assert_eq!(path_name("/home/u/Alpha_Project/"), "Alpha_Project");
        assert_eq!(path_name("/"), "");
        assert_eq!(path_name("a/./b"), "b");
    }
}
