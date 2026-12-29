//! `ds work-order amend-boundary` (`core/work_orders/amend_boundary.py`): replace a work order's
//! `Module boundary:` clause, recording the prior paths and the reason.
//!
//! The new paths must exist under the work order's own project path (any repository under it,
//! for a container). Python records the amendment as a `work_order.boundary_amended` event and
//! then writes the new description straight onto the row (`description`, `updated_at`); there is
//! no projection tick, so the event waits in the spool. The event is written FIRST and a failed
//! write is reported (`event_emitted` false) but does not stop the row being rewritten.
//!
//! Not ported: a work order bound to a checkout (the roots depend on revalidating the checkout
//! against git history), and a project with no registered path (Python then judges the paths
//! against its own `--source-root`, which only it knows). Both leave the command to Python
//! before anything is written.

use std::path::PathBuf;
use std::time::Duration;

use ds_authority::pytext;
use rusqlite::{Connection, OpenFlags, OptionalExtension};
use serde_json::{json, Value};

use crate::admission::{boundary_globs, is_boundary_path};
use crate::create::compose_module_boundary;
use crate::emit::{self, sdlc_trace};
use crate::roots::{self, py_path_str};
use crate::{DoorError, Env, Result};

/// Long enough to distinguish a correction from a widening.
const MIN_REASON: usize = 30;

/// `_strip_clause`: the description with its first `Module boundary:` clause removed.
///
/// The clause runs to the end of its sentence: a newline, or a `.` that is last or followed by a
/// space or newline. Indexes are characters, as in Python.
pub fn strip_clause(description: &str) -> String {
    const MARKER: &str = "Module boundary:";
    let Some(start) = description.find(MARKER) else {
        return description.trim_end_matches(pytext::is_space).to_string();
    };
    let tail: Vec<char> = description[start + MARKER.len()..].chars().collect();
    let mut end = tail.len();
    for (index, c) in tail.iter().enumerate() {
        if *c == '\n' {
            end = index;
            break;
        }
        if *c == '.' && (index + 1 >= tail.len() || matches!(tail[index + 1], ' ' | '\n')) {
            end = index + 1;
            break;
        }
    }
    let rest: String = tail[end..].iter().collect();
    format!("{}{}", &description[..start], rest)
        .trim_end_matches(pytext::is_space)
        .to_string()
}

fn connect(env: &Env) -> Result<Connection> {
    // `sqlite3.connect(str(db_path))`: no pragmas, the default five-second lock wait.
    let conn = Connection::open_with_flags(
        &env.db,
        OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_URI,
    )?;
    conn.busy_timeout(Duration::from_secs(5))?;
    Ok(conn)
}

/// `amend_module_boundary`: the document the command prints.
pub fn amend_module_boundary(
    env: &Env,
    work_order_id: &str,
    module_boundary: &str,
    reason: &str,
) -> Result<Value> {
    let text = pytext::strip(reason);
    if text.chars().count() < MIN_REASON {
        return Ok(json!({
            "ok": false,
            "error": format!(
                "Amending a boundary needs a reason a later reader can weigh \u{2014} enough to \
                 tell a correction from a widening ({MIN_REASON}+ characters). A boundary \
                 quietly widened to admit a refused task is the escape hatch becoming the \
                 norm, which is what this records against."
            ),
        }));
    }
    let declared = pytext::strip(module_boundary);
    if declared.is_empty() {
        return Ok(json!({"ok": false, "error": "No module boundary given."}));
    }
    if !env.db.exists() {
        return Err(DoorError::Runtime(
            "Dream Studio SQLite authority is missing. Run `ds migrate init` first.".into(),
        ));
    }

    let conn = connect(env)?;
    let row: Option<(Option<String>, Option<String>)> = conn
        .query_row(
            "SELECT project_id, description FROM business_work_orders WHERE work_order_id = ?",
            [work_order_id],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    drop(conn);
    let Some((project_id, description)) = row else {
        return Ok(json!({
            "ok": false,
            "error": format!("Work order not found: {work_order_id}"),
        }));
    };
    let previous_description = description.unwrap_or_default();
    let previous = boundary_globs(&previous_description);

    let parts: Vec<&str> = declared
        .split(',')
        .map(|p| pytext::strip(pytext::strip(p).trim_end_matches('.')))
        .filter(|p| !p.is_empty())
        .collect();

    let project = roots::resolve(&env.db, work_order_id);
    if project.bound {
        return Err(DoorError::Refused(
            "the work order is bound to a checkout".into(),
        ));
    }
    let searched: Vec<String> = if !project.roots.is_empty() {
        let mut search: Vec<PathBuf> = project.roots.clone();
        if project.is_container {
            if let Some(d) = &project.declared {
                search.push(d.clone());
            }
        }
        search.iter().map(|r| py_path_str(r)).collect()
    } else if let Some(d) = &project.declared {
        return Ok(json!({
            "ok": false,
            "error": format!(
                "The project's registered path {} could not be resolved ({}), so the boundary \
                 cannot be checked against it. Fix the project path; --source-root is only \
                 used for a project with no path.",
                py_path_str(d),
                project.reason.as_deref().unwrap_or("None"),
            ),
        }));
    } else {
        return Err(DoorError::Refused(
            "the project has no registered path: Python judges against its own source root".into(),
        ));
    };
    let searched_json: Vec<Value> = searched
        .iter()
        .map(|p| json!({"path": p, "source": "project_path"}))
        .collect();

    let missing: Vec<&str> = parts
        .iter()
        .copied()
        .filter(|p| !searched.iter().any(|r| PathBuf::from(r).join(p).exists()))
        .collect();
    if !missing.is_empty() {
        let where_ = searched
            .iter()
            .map(|r| format!("{r} (project_path)"))
            .collect::<Vec<_>>()
            .join("; ");
        return Ok(json!({
            "ok": false,
            "searched_roots": searched_json,
            "error": format!(
                "Refused \u{2014} these paths do not exist under any searched root: {}. \
                 Searched: {where_}. A boundary may only name files or directories that \
                 already exist; otherwise this becomes a way to widen scope until a refused \
                 task is admitted. A file that does not exist yet can only be named by its \
                 directory, which widens the boundary to everything in it.",
                missing.join(", "),
            ),
        }));
    }

    let usable: Vec<String> = parts
        .iter()
        .filter(|p| is_boundary_path(p))
        .map(|p| p.to_string())
        .collect();
    if usable.is_empty() {
        return Ok(json!({
            "ok": false,
            "error": "Nothing here the boundary parser would keep \u{2014} it retains \
                      comma-separated parts that name a path: one containing '/' or '.', or a \
                      plain directory name. Storing an unparseable boundary would look \
                      declared and match nothing, which is the failure \
                      `compose_module_boundary` exists to end.",
        }));
    }
    let mut left = previous.clone();
    let mut right = usable.clone();
    left.sort();
    right.sort();
    if left == right {
        return Ok(json!({
            "ok": false,
            "error": "That is already the boundary; nothing to amend.",
        }));
    }

    let rebuilt = compose_module_boundary(
        &strip_clause(&previous_description),
        Some(&usable.join(", ")),
    );
    let now = env.now();
    let trace = sdlc_trace(
        &[
            (
                "project_id",
                project_id.as_ref().map(|p| json!(p)).unwrap_or(Value::Null),
            ),
            ("work_order_id", json!(work_order_id)),
        ],
        None,
    );
    let envelope = emit::envelope(
        env,
        "work_order.boundary_amended",
        json!({
            "module_boundary": usable,
            "previous": previous,
            "reason": text,
            "description": rebuilt,
        }),
        "info",
        trace,
        &now,
    );
    let emit_error = emit::spool_event_full(env, &envelope).err();

    let conn = connect(env)?;
    conn.execute(
        "UPDATE business_work_orders SET description = ?, updated_at = ? WHERE work_order_id = ?",
        rusqlite::params![rebuilt, now, work_order_id],
    )?;
    drop(conn);

    let mut doc = json!({
        "ok": true,
        "work_order_id": work_order_id,
        "module_boundary": usable,
        "previous": previous,
        "reason": text,
        "searched_roots": searched_json,
        "event_emitted": emit_error.is_none(),
    });
    if let Some(e) = emit_error {
        doc["event_error"] = json!(e);
    }
    Ok(doc)
}

#[cfg(test)]
mod tests {
    use super::strip_clause;

    #[test]
    fn the_clause_is_cut_to_the_end_of_its_sentence() {
        assert_eq!(strip_clause("Body.\n\nModule boundary: a, b."), "Body.");
        assert_eq!(strip_clause("Module boundary: a/b.c. After."), " After.");
        assert_eq!(strip_clause("x Module boundary: a\nnext"), "x \nnext");
        assert_eq!(strip_clause("no clause here  "), "no clause here");
        assert_eq!(strip_clause("Module boundary: a.b"), "");
    }
}
