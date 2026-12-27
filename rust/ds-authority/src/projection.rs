//! The event-to-row replay of `business_work_orders`.
//!
//! A port of `core/projections/work_order_projection.py`. `apply_event_at` returns 1 for an
//! applied event and 0 for a skipped one (already applied, no work-order id, unusable
//! payload), exactly as `WorkOrderProjection.handle` does.
//!
//! Where Python would raise on a value SQLite cannot bind (a dict or list in a text
//! column) or on a non-string id, this port returns `AuthorityError::Unbindable` instead
//! of guessing; it never stores something Python would not.

use rusqlite::types::Value as Sql;
use rusqlite::{params_from_iter, Connection, OptionalExtension};
use serde_json::Value;

use crate::error::{AuthorityError, Result};
use crate::lifecycle::{
    is_blockable, status_for_event, DEFAULT_WORK_ORDER_PRIORITY, WORK_ORDER_PRIORITIES,
};

const TABLE: &str = "business_work_orders";
const CREATED: &str = "created";

/// Python truthiness of a JSON value.
fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// `a or b` over optional JSON members; an absent `b` is `None` (Python's `get` default).
fn py_or<'a>(a: Option<&'a Value>, b: Option<&'a Value>) -> Value {
    match a {
        Some(v) if truthy(v) => v.clone(),
        _ => b.cloned().unwrap_or(Value::Null),
    }
}

/// An id that must be text. Python would bind any scalar; the port refuses the rest rather
/// than store a differently-typed value.
fn id_text(field: &str, v: &Value) -> Result<Option<String>> {
    match v {
        Value::Null => Ok(None),
        Value::String(s) => Ok(Some(s.clone())),
        _ => Err(AuthorityError::Unbindable {
            field: field.to_string(),
            why: "an id must be a string",
        }),
    }
}

/// What `sqlite3` would bind for a JSON value.
fn bind(field: &str, v: &Value) -> Result<Sql> {
    Ok(match v {
        Value::Null => Sql::Null,
        Value::Bool(b) => Sql::Integer(i64::from(*b)),
        Value::String(s) => Sql::Text(s.clone()),
        Value::Number(n) => match (n.as_i64(), n.as_f64()) {
            (Some(i), _) => Sql::Integer(i),
            (None, Some(f)) if !n.is_u64() => Sql::Real(f),
            _ => {
                return Err(AuthorityError::Unbindable {
                    field: field.to_string(),
                    why: "integer out of SQLite's range",
                })
            }
        },
        Value::Array(_) | Value::Object(_) => {
            return Err(AuthorityError::Unbindable {
                field: field.to_string(),
                why: "a container cannot be a column value",
            })
        }
    })
}

fn text(s: &str) -> Sql {
    Sql::Text(s.to_string())
}

fn opt_text(s: Option<&str>) -> Sql {
    s.map(text).unwrap_or(Sql::Null)
}

/// A phase a work order can be blocked from, or `None`; never a value the column refuses.
fn open_phase(v: Option<&Value>) -> Option<String> {
    match v {
        Some(Value::String(s)) => {
            let t = s.trim();
            is_blockable(t).then(|| t.to_string())
        }
        _ => None,
    }
}

/// A declared priority, or the default.
fn coerce_priority(v: Option<&Value>) -> String {
    if let Some(Value::String(s)) = v {
        let t = s.trim();
        if WORK_ORDER_PRIORITIES.contains(&t) {
            return t.to_string();
        }
    }
    DEFAULT_WORK_ORDER_PRIORITY.to_string()
}

fn remembers_block_phase(conn: &Connection) -> Result<bool> {
    let mut stmt = conn.prepare(&format!("PRAGMA table_info({TABLE})"))?;
    let names = stmt.query_map([], |r| r.get::<_, String>(1))?;
    for n in names {
        if n? == "blocked_from_status" {
            return Ok(true);
        }
    }
    Ok(false)
}

/// `INSERT ... ON CONFLICT(work_order_id) DO UPDATE SET` every other column.
fn safe_upsert(conn: &Connection, row: Vec<(&'static str, Sql)>) -> Result<usize> {
    let cols: Vec<&str> = row.iter().map(|(c, _)| *c).collect();
    let placeholders = vec!["?"; cols.len()].join(", ");
    let update = cols
        .iter()
        .filter(|c| **c != "work_order_id")
        .map(|c| format!("{c} = excluded.{c}"))
        .collect::<Vec<_>>()
        .join(", ");
    let sql = format!(
        "INSERT INTO {TABLE} ({}) VALUES ({placeholders}) \
         ON CONFLICT(work_order_id) DO UPDATE SET {update}",
        cols.join(", ")
    );
    conn.execute(&sql, params_from_iter(row.into_iter().map(|(_, v)| v)))?;
    Ok(1)
}

/// `INSERT OR IGNORE` a minimal row so a following upsert never meets a missing one.
fn ensure_skeleton(
    conn: &Connection,
    work_order_id: &str,
    project_id: Option<&str>,
    now: &str,
) -> Result<()> {
    conn.execute(
        &format!(
            "INSERT OR IGNORE INTO {TABLE} (work_order_id, project_id, status, last_updated_at) \
             VALUES (?, ?, ?, ?)"
        ),
        rusqlite::params![work_order_id, project_id, CREATED, now],
    )?;
    Ok(())
}

fn already_processed(conn: &Connection, event_id: &str) -> Result<bool> {
    Ok(conn
        .query_row(
            &format!(
                "SELECT 1 FROM {TABLE} WHERE source_event_id = ?1 OR last_event_id = ?1 LIMIT 1"
            ),
            [event_id],
            |_| Ok(()),
        )
        .optional()?
        .is_some())
}

fn required_text<'a>(event: &'a Value, key: &'static str) -> Result<&'a str> {
    event
        .get(key)
        .and_then(Value::as_str)
        .ok_or(AuthorityError::MissingField(key))
}

/// Apply one canonical event, stamping `now` as the wall clock.
pub fn apply_event(conn: &Connection, event: &Value) -> Result<usize> {
    apply_event_at(conn, event, &ds_events::writer::utc_isoformat_now())
}

/// Apply every event in order; the sum of applied events.
pub fn replay(conn: &Connection, events: &[Value]) -> Result<usize> {
    let mut applied = 0;
    for e in events {
        applied += apply_event(conn, e)?;
    }
    Ok(applied)
}

/// Apply one canonical event with an explicit clock (`WorkOrderProjection.handle`).
pub fn apply_event_at(conn: &Connection, event: &Value, now: &str) -> Result<usize> {
    let event_id = required_text(event, "event_id")?;
    if already_processed(conn, event_id)? {
        return Ok(0);
    }
    let event_type = required_text(event, "event_type")?;
    let ts = required_text(event, "event_timestamp")?;

    let payload_val = event.get("payload");
    let empty = Value::Object(Default::default());
    let payload = match payload_val {
        Some(v) if truthy(v) => v,
        _ => &empty,
    };
    let Some(pobj) = payload.as_object() else {
        return Err(AuthorityError::Unbindable {
            field: "payload".into(),
            why: "a payload must be an object",
        });
    };

    let wo_val = py_or(event.get("work_order_id"), pobj.get("work_order_id"));
    let Some(work_order_id) = id_text("work_order_id", &wo_val)?.filter(|s| !s.is_empty()) else {
        return Ok(0);
    };
    let project_id = id_text(
        "project_id",
        &py_or(event.get("project_id"), pobj.get("project_id")),
    )?;
    let milestone_id = id_text(
        "milestone_id",
        &py_or(event.get("milestone_id"), pobj.get("milestone_id")),
    )?;
    let wo = work_order_id.as_str();

    if event_type == "work_order.created" {
        return handle_created(
            conn,
            wo,
            project_id.as_deref(),
            milestone_id.as_deref(),
            pobj,
            event_id,
            ts,
            now,
        );
    }
    ensure_skeleton(conn, wo, project_id.as_deref(), now)?;

    let wo_text = || ("work_order_id", text(wo));
    let last = |event_id: &str, at: &str| {
        [
            ("last_event_id", text(event_id)),
            ("last_updated_at", text(at)),
        ]
    };

    match event_type {
        "work_order.started" => {
            let mut row = vec![
                wo_text(),
                ("status", text(status_for_event(event_type).unwrap())),
                ("started_at", text(ts)),
            ];
            row.extend(last(event_id, now));
            safe_upsert(conn, row)
        }
        "work_order.review_requested" | "work_order.pushed" | "work_order.ci_failed" => {
            let mut row = vec![
                wo_text(),
                ("status", text(status_for_event(event_type).unwrap())),
            ];
            row.extend(last(event_id, now));
            // A CI failure is a blocker, derived rather than chosen.
            if event_type == "work_order.ci_failed" {
                row.push(("priority", text("blocker")));
            }
            safe_upsert(conn, row)
        }
        "work_order.blocked" => {
            let reason = py_or(pobj.get("reason"), pobj.get("block_reason"));
            let mut row = vec![
                wo_text(),
                ("status", text("blocked")),
                ("blocked_at", text(ts)),
                ("block_reason", bind("block_reason", &reason)?),
            ];
            row.extend(last(event_id, now));
            if remembers_block_phase(conn)? {
                row.push((
                    "blocked_from_status",
                    opt_text(open_phase(pobj.get("from_status")).as_deref()),
                ));
            }
            safe_upsert(conn, row)
        }
        "work_order.unblocked" => {
            let remembers = remembers_block_phase(conn)?;
            let mut back_to = open_phase(pobj.get("to_status"));
            if back_to.is_none() && remembers {
                let recorded: Option<Option<String>> = conn
                    .query_row(
                        &format!("SELECT blocked_from_status FROM {TABLE} WHERE work_order_id = ?"),
                        [wo],
                        |r| r.get(0),
                    )
                    .optional()?;
                back_to = recorded
                    .flatten()
                    .and_then(|s| open_phase(Some(&Value::String(s))));
            }
            let mut row = vec![
                wo_text(),
                ("status", text(back_to.as_deref().unwrap_or("in_progress"))),
                ("unblocked_at", text(ts)),
                ("block_reason", Sql::Null),
            ];
            row.extend(last(event_id, now));
            if remembers {
                row.push(("blocked_from_status", Sql::Null));
            }
            safe_upsert(conn, row)
        }
        "work_order.reopened" => {
            let mut row = vec![
                wo_text(),
                ("status", text("in_progress")),
                ("closed_at", Sql::Null),
            ];
            row.extend(last(event_id, now));
            safe_upsert(conn, row)
        }
        "work_order.closed" | "work_order.cancelled" => {
            let mut row = vec![
                wo_text(),
                ("status", text(status_for_event(event_type).unwrap())),
                ("closed_at", text(ts)),
            ];
            row.extend(last(event_id, now));
            safe_upsert(conn, row)
        }
        "work_order.deleted" => {
            let mut row = vec![wo_text(), ("status", text("deleted"))];
            row.extend(last(event_id, now));
            safe_upsert(conn, row)
        }
        "work_order.reordered" => {
            let Some(order) = pobj.get("sequence_order").filter(|v| v.is_i64()) else {
                return Ok(0);
            };
            conn.execute(
                &format!(
                    "UPDATE {TABLE} SET sequence_order = ?, last_event_id = ?, \
                     last_updated_at = ? WHERE work_order_id = ?"
                ),
                rusqlite::params![order.as_i64(), event_id, ts, wo],
            )?;
            Ok(1)
        }
        "work_order.dependency_added" | "work_order.dependency_removed" => {
            let Some(dep) = pobj
                .get("depends_on_id")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
            else {
                return Ok(0);
            };
            if event_type == "work_order.dependency_added" {
                ensure_skeleton(conn, dep, project_id.as_deref(), now)?;
                conn.execute(
                    "INSERT OR IGNORE INTO work_order_dependencies \
                     (work_order_id, depends_on_id, created_at) VALUES (?, ?, ?)",
                    rusqlite::params![wo, dep, ts],
                )?;
            } else {
                conn.execute(
                    "DELETE FROM work_order_dependencies \
                     WHERE work_order_id = ? AND depends_on_id = ?",
                    rusqlite::params![wo, dep],
                )?;
            }
            conn.execute(
                &format!(
                    "UPDATE {TABLE} SET last_event_id = ?, last_updated_at = ? \
                     WHERE work_order_id = ?"
                ),
                rusqlite::params![event_id, ts, wo],
            )?;
            Ok(1)
        }
        // Declared by Python's `consumed_event_types` but unhandled, or foreign: skipped,
        // after the skeleton above, as Python does.
        _ => Ok(0),
    }
}

#[allow(clippy::too_many_arguments)]
fn handle_created(
    conn: &Connection,
    wo: &str,
    project_id: Option<&str>,
    milestone_id: Option<&str>,
    payload: &serde_json::Map<String, Value>,
    event_id: &str,
    ts: &str,
    now: &str,
) -> Result<usize> {
    let title = bind("title", payload.get("title").unwrap_or(&Value::Null))?;
    let wo_type = bind("type", payload.get("type").unwrap_or(&Value::Null))?;
    let symptom = bind(
        "originating_symptom",
        payload.get("originating_symptom").unwrap_or(&Value::Null),
    )?;
    let description = bind(
        "description",
        payload.get("description").unwrap_or(&Value::Null),
    )?;
    let priority = coerce_priority(payload.get("priority"));

    // INSERT OR IGNORE keeps a skeleton written by an out-of-order event.
    conn.execute(
        &format!(
            "INSERT OR IGNORE INTO {TABLE} \
             (work_order_id, project_id, milestone_id, title, work_order_type, status, \
              created_at, source_event_id, last_event_id, last_updated_at, \
              originating_symptom, description, priority) \
             VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        ),
        params_from_iter([
            text(wo),
            opt_text(project_id),
            opt_text(milestone_id),
            title.clone(),
            wo_type.clone(),
            text(CREATED),
            text(ts),
            text(event_id),
            text(event_id),
            text(now),
            symptom.clone(),
            description,
            text(&priority),
        ]),
    )?;
    // Fill what only the created event carries. `description` is deliberately absent, as in
    // Python: a skeleton row keeps the description it had.
    conn.execute(
        &format!(
            "UPDATE {TABLE} SET \
               project_id = COALESCE(project_id, ?), \
               milestone_id = COALESCE(milestone_id, ?), \
               title = COALESCE(title, ?), \
               work_order_type = COALESCE(work_order_type, ?), \
               created_at = COALESCE(created_at, ?), \
               source_event_id = COALESCE(source_event_id, ?), \
               originating_symptom = COALESCE(originating_symptom, ?), \
               priority = COALESCE(priority, ?), \
               last_updated_at = ? \
             WHERE work_order_id = ?"
        ),
        params_from_iter([
            opt_text(project_id),
            opt_text(milestone_id),
            title,
            wo_type,
            text(ts),
            text(event_id),
            symptom,
            text(&priority),
            text(now),
            text(wo),
        ]),
    )?;
    Ok(1)
}
