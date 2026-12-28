//! `ds work-order block`, `unblock`, `review`, `pushed` and `ci-failed`
//! (`core/work_orders/mutations.py`: `block_work_order`, `unblock_work_order`,
//! `advance_work_order`).
//!
//! Each door reads the work order, refuses with Python's sentence when the transition is not
//! allowed, writes the row directly (Python mirrors the projection so a read right after sees
//! the change), and then spools the event. None of them ticks the projections afterwards, so
//! the canonical row appears on the next ingest, as with Python. A failed spool write is
//! reported on `advance` and swallowed by `block` and `unblock`, exactly as Python does.

use ds_authority::lifecycle::{blockable_statuses, is_blockable, transition_refusal};
use rusqlite::{Connection, OptionalExtension};
use serde_json::{json, Map, Value};

use crate::emit::{self, sdlc_trace};
use crate::{open, DoorError, Env, Result};

fn opt(v: &Option<String>) -> Value {
    v.as_ref().map(|s| json!(s)).unwrap_or(Value::Null)
}

/// `str(x)` of a possibly-NULL column, as an f-string spells it.
fn shown(v: &Option<String>) -> &str {
    v.as_deref().unwrap_or("None")
}

fn not_found(work_order_id: &str) -> Value {
    json!({"ok": false, "error": format!("Work order not found: {work_order_id}")})
}

/// `remembers_block_phase`: has migration 158 given this authority `blocked_from_status`?
fn remembers_block_phase(conn: &Connection) -> Result<bool> {
    let mut stmt = conn.prepare("PRAGMA table_info(business_work_orders)")?;
    let names = stmt.query_map([], |r| r.get::<_, String>(1))?;
    for name in names {
        if name? == "blocked_from_status" {
            return Ok(true);
        }
    }
    Ok(false)
}

/// The SDLC trace these three doors stamp: no milestone, the work order then its project.
fn trace(work_order_id: &str, project_id: &Option<String>) -> Value {
    sdlc_trace(
        &[
            ("work_order_id", json!(work_order_id)),
            ("project_id", opt(project_id)),
        ],
        None,
    )
}

/// `block_work_order`: from an open phase, remembering which.
pub fn block_work_order(env: &Env, work_order_id: &str, reason: &str) -> Result<Value> {
    let conn = open(env)?;
    let row: Option<(Option<String>, Option<String>, Option<String>)> = conn
        .query_row(
            "SELECT title, project_id, status FROM business_work_orders WHERE work_order_id = ?",
            [work_order_id],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .optional()?;
    let Some((title, project_id, current)) = row else {
        return Ok(not_found(work_order_id));
    };
    if !current.as_deref().is_some_and(is_blockable) {
        let phases: Vec<&str> = blockable_statuses().collect();
        return Ok(json!({
            "ok": false,
            "error": format!(
                "Work order {work_order_id} is {}; only an open phase ({}) can be blocked.",
                shown(&current),
                phases.join(", ")
            ),
            "status": opt(&current),
        }));
    }
    let now = env.now();
    let remembered = remembers_block_phase(&conn)?;
    let sql = format!(
        "UPDATE business_work_orders SET status = ?, blocked_at = ?, block_reason = ?, \
         updated_at = ?, last_updated_at = ?{} WHERE work_order_id = ?",
        if remembered {
            ", blocked_from_status = ?"
        } else {
            ""
        }
    );
    if remembered {
        conn.execute(
            &sql,
            rusqlite::params!["blocked", now, reason, now, now, current, work_order_id],
        )?;
    } else {
        conn.execute(
            &sql,
            rusqlite::params!["blocked", now, reason, now, now, work_order_id],
        )?;
    }
    let from = current.clone().unwrap_or_default();
    let envelope = emit::envelope(
        env,
        "work_order.blocked",
        json!({
            "work_order_id": work_order_id,
            "title": opt(&title),
            "project_id": opt(&project_id),
            "reason": reason,
            "from_status": from,
        }),
        "warning",
        trace(work_order_id, &project_id),
        &now,
    );
    let _ = emit::spool_event(env, &envelope);
    Ok(json!({
        "ok": true,
        "work_order_id": work_order_id,
        "status": "blocked",
        "block_reason": reason,
        "from_status": from,
    }))
}

/// `unblock_work_order`: back to the phase it was blocked from (`in_progress` when none is
/// recorded).
pub fn unblock_work_order(env: &Env, work_order_id: &str) -> Result<Value> {
    let conn = open(env)?;
    let row: Option<(Option<String>, Option<String>, Option<String>)> = conn
        .query_row(
            "SELECT title, status, project_id FROM business_work_orders WHERE work_order_id = ?",
            [work_order_id],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .optional()?;
    let Some((title, status, project_id)) = row else {
        return Ok(not_found(work_order_id));
    };
    if status.as_deref() != Some("blocked") {
        return Ok(json!({
            "ok": false,
            "error": format!("Work order is not blocked (status: {})", shown(&status)),
        }));
    }
    let remembers = remembers_block_phase(&conn)?;
    let recorded: Option<String> = if remembers {
        conn.query_row(
            "SELECT blocked_from_status FROM business_work_orders WHERE work_order_id = ?",
            [work_order_id],
            |r| r.get(0),
        )?
    } else {
        None
    };
    let back_to = match recorded {
        Some(s) if is_blockable(&s) => s,
        _ => "in_progress".to_string(),
    };
    let now = env.now();
    let sql = format!(
        "UPDATE business_work_orders SET status = ?, unblocked_at = ?, block_reason = NULL, \
         updated_at = ?, last_updated_at = ?{} WHERE work_order_id = ?",
        if remembers {
            ", blocked_from_status = NULL"
        } else {
            ""
        }
    );
    conn.execute(
        &sql,
        rusqlite::params![back_to, now, now, now, work_order_id],
    )?;
    let envelope = emit::envelope(
        env,
        "work_order.unblocked",
        json!({
            "work_order_id": work_order_id,
            "title": opt(&title),
            "project_id": opt(&project_id),
            "to_status": back_to,
        }),
        "info",
        trace(work_order_id, &project_id),
        &now,
    );
    let _ = emit::spool_event(env, &envelope);
    Ok(json!({"ok": true, "work_order_id": work_order_id, "status": back_to}))
}

/// The three transitions between "working on it" and "it worked": the target status, the
/// event each emits, and the `ds work-order` command that asks for it.
const ADVANCE: &[(&str, &str)] = &[
    ("in_review", "work_order.review_requested"),
    ("pushed", "work_order.pushed"),
    ("ci_issues", "work_order.ci_failed"),
];

/// `advance_work_order`: move to `in_review`, `pushed` or `ci_issues`.
pub fn advance_work_order(
    env: &Env,
    work_order_id: &str,
    to: &str,
    note: Option<&str>,
) -> Result<Value> {
    let Some((_, event_type)) = ADVANCE.iter().find(|(status, _)| *status == to) else {
        return Err(DoorError::Refused(format!(
            "{to:?} is not a transition this door performs"
        )));
    };
    let conn = open(env)?;
    let row: Option<(Option<String>, Option<String>, Option<String>)> = conn
        .query_row(
            "SELECT title, project_id, status FROM business_work_orders WHERE work_order_id = ?",
            [work_order_id],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .optional()?;
    let Some((title, project_id, current)) = row else {
        return Ok(not_found(work_order_id));
    };
    if current.as_deref() == Some(to) {
        return Ok(json!({
            "ok": true, "already": true, "work_order_id": work_order_id, "status": to,
        }));
    }
    if let Some(refusal) = transition_refusal(work_order_id, current.as_deref(), to) {
        return Ok(json!({"ok": false, "error": refusal, "status": opt(&current)}));
    }
    let now = env.now();
    // A CI failure is a blocker, and the row and the projection must both say so.
    let status = ds_authority::lifecycle::status_for_event(event_type).expect("a declared event");
    if to == "ci_issues" {
        conn.execute(
            "UPDATE business_work_orders SET status = ?, priority = 'blocker', updated_at = ?, \
             last_updated_at = ? WHERE work_order_id = ?",
            rusqlite::params![status, now, now, work_order_id],
        )?;
    } else {
        conn.execute(
            "UPDATE business_work_orders SET status = ?, updated_at = ?, last_updated_at = ? \
             WHERE work_order_id = ?",
            rusqlite::params![status, now, now, work_order_id],
        )?;
    }
    let mut payload = Map::new();
    payload.insert("work_order_id".into(), json!(work_order_id));
    payload.insert("title".into(), opt(&title));
    payload.insert("project_id".into(), opt(&project_id));
    payload.insert("from_status".into(), opt(&current));
    if let Some(note) = note.filter(|n| !n.is_empty()) {
        payload.insert("note".into(), json!(note));
    }
    let envelope = emit::envelope(
        env,
        event_type,
        Value::Object(payload),
        if to == "ci_issues" { "warning" } else { "info" },
        trace(work_order_id, &project_id),
        &now,
    );
    let event_write_error = emit::spool_event(env, &envelope).err();
    let mut out = Map::new();
    out.insert("ok".into(), json!(true));
    out.insert("work_order_id".into(), json!(work_order_id));
    out.insert("title".into(), opt(&title));
    out.insert("status".into(), json!(to));
    out.insert("from_status".into(), opt(&current));
    if let Some(e) = event_write_error {
        out.insert("event_write_error".into(), json!(e));
    }
    Ok(Value::Object(out))
}
