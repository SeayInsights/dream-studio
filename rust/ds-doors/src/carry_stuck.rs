//! The reading half of `core/work_orders/carry_over.py` that a carry-over asks before it moves
//! anything: every carry record in the authority (`_carry_records`), and which carried tasks are
//! unfinished and what `ds work-order carry-repair` would do with each (`find_stuck_carries`,
//! `_why_not_repairable`). The repair itself is not ported; only its listing is, because the
//! "Already carried" text names a command only for a task the repair will finish.
//!
//! A value in a record that is not a non-empty string is read as absent, where Python reads it by
//! truthiness; a record is only ever written by `carry_over` and `carry-repair`, which write
//! strings there.

use std::collections::{BTreeSet, HashMap};

use ds_authority::artifacts;
use rusqlite::{Connection, OpenFlags, OptionalExtension};
use serde_json::{Map, Value};

use crate::Env;

pub(crate) const CARRY_KIND: &str = "report";
pub(crate) const CARRY_KEY: &str = "carry_over";

/// A string value that is not empty (`x.get(k) or ...` for the strings a record holds).
pub(crate) fn text(v: Option<&Value>) -> Option<String> {
    match v {
        Some(Value::String(s)) if !s.is_empty() => Some(s.clone()),
        _ => None,
    }
}

/// `_carry_records`: every carry record in the authority as (the work order it is stored on, the
/// parsed record). Rows that are not a JSON object are skipped, and a missing artifact table is
/// no records.
pub(crate) fn carry_records(conn: &Connection) -> Vec<(String, Map<String, Value>)> {
    let Ok(mut stmt) = conn.prepare(
        "SELECT work_order_id, content FROM business_work_order_artifacts \
         WHERE kind = ? AND instance_key = ?",
    ) else {
        return Vec::new();
    };
    let Ok(rows) = stmt.query_map([CARRY_KIND, CARRY_KEY], |r| {
        Ok((r.get::<_, String>(0)?, r.get::<_, Option<String>>(1)?))
    }) else {
        return Vec::new();
    };
    let mut records = Vec::new();
    for row in rows {
        let Ok((stored_on, content)) = row else {
            return Vec::new();
        };
        let Ok((Some(body), _)) = artifacts::unwrap(content.as_deref()) else {
            continue;
        };
        if let Ok(Value::Object(payload)) = serde_json::from_str::<Value>(&body) {
            records.push((stored_on, payload));
        }
    }
    records
}

/// One carried task as the records describe it.
#[derive(Default)]
struct Link {
    to_task_id: Option<String>,
    carried_to: Option<String>,
    named_on: BTreeSet<String>,
}

/// A carried task whose carry is unfinished (`find_stuck_carries`).
pub(crate) struct Stuck {
    pub work_order_id: String,
    pub task_id: String,
    /// `basis` is `destination_record`: the source's own record does not name the task.
    pub only_destination_record: bool,
    pub status: String,
    pub destination_copy_present: bool,
}

/// Is the copy there, following it onward when it was itself carried? In a chain the copy on D of
/// a task carried A->D reads `deleted` once D carries it on to E; the work continues on E.
fn alive(
    conn: &Connection,
    links: &HashMap<String, Link>,
    task_id: Option<&str>,
    work_order: Option<&str>,
    seen: &mut Vec<String>,
) -> bool {
    let (Some(task_id), Some(work_order)) = (task_id, work_order) else {
        return false;
    };
    let status: Option<String> = conn
        .query_row(
            "SELECT status FROM business_tasks WHERE task_id = ? AND work_order_id = ?",
            [task_id, work_order],
            |r| r.get(0),
        )
        .optional()
        .unwrap_or(None);
    let Some(status) = status else {
        return false;
    };
    if status != "deleted" {
        return true;
    }
    let Some(onward) = links.get(task_id) else {
        return false;
    };
    if seen.iter().any(|s| s == task_id) {
        return false;
    }
    seen.push(task_id.to_string());
    alive(
        conn,
        links,
        onward.to_task_id.as_deref(),
        onward.carried_to.as_deref(),
        seen,
    )
}

/// `find_stuck_carries`, with no project filter: the carried tasks that are not finished, which is
/// to say still open on the source, or not named by the source's record, or not named by the
/// destination's. Read-only, sorted by (source work order, task). A link is found by the carried
/// task's own id, never by a record's `carried_from`.
pub(crate) fn find_stuck_carries(env: &Env) -> Vec<Stuck> {
    let Ok(conn) = Connection::open_with_flags(
        &env.db,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_URI,
    ) else {
        return Vec::new();
    };
    let mut links: HashMap<String, Link> = HashMap::new();
    for (stored_on, payload) in carry_records(&conn) {
        let Some(entries) = payload.get("moved").and_then(Value::as_array) else {
            continue;
        };
        for entry in entries.iter().filter_map(Value::as_object) {
            let Some(task_id) = text(entry.get("from_task_id")) else {
                continue;
            };
            let mut destination =
                text(entry.get("carried_to")).or_else(|| text(payload.get("carried_to")));
            let from_elsewhere = match payload.get("carried_from") {
                None | Some(Value::Null) => false,
                Some(Value::String(s)) => *s != stored_on,
                Some(_) => true,
            };
            if destination.is_none() && from_elsewhere {
                destination = Some(stored_on.clone());
            }
            let link = links.entry(task_id).or_default();
            link.named_on.insert(stored_on.clone());
            link.to_task_id = link.to_task_id.take().or(text(entry.get("to_task_id")));
            link.carried_to = link.carried_to.take().or(destination);
        }
    }

    let mut stuck = Vec::new();
    for (task_id, link) in &links {
        let row: Option<(String, String)> = conn
            .query_row(
                "SELECT t.status, t.work_order_id FROM business_tasks t \
                 JOIN business_work_orders w ON w.work_order_id = t.work_order_id \
                 WHERE t.task_id = ?",
                [task_id],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()
            .unwrap_or(None);
        let Some((status, source)) = row else {
            continue;
        };
        if status == "complete" || status == "cancelled" {
            continue;
        }
        let recorded = link.named_on.contains(&source);
        let linked = link
            .carried_to
            .as_ref()
            .is_some_and(|d| link.named_on.contains(d));
        if status == "deleted" && recorded && linked {
            continue; // moved, and recorded on both sides: finished
        }
        let present = alive(
            &conn,
            &links,
            link.to_task_id.as_deref(),
            link.carried_to.as_deref(),
            &mut Vec::new(),
        );
        stuck.push(Stuck {
            work_order_id: source,
            task_id: task_id.clone(),
            only_destination_record: !recorded,
            status,
            destination_copy_present: present,
        });
    }
    stuck.sort_by(|a, b| (&a.work_order_id, &a.task_id).cmp(&(&b.work_order_id, &b.task_id)));
    stuck
}

/// `_why_not_repairable(item, include_destination_record=True)`: why `carry-repair` will not touch
/// this item even when told to repair the ones only the destination names, or `None` when it will.
pub(crate) fn why_not_repairable(item: &Stuck) -> Option<&'static str> {
    if item.destination_copy_present {
        return None;
    }
    Some(if item.status == "deleted" {
        "the row here is already deleted and the copy on the destination is not there, so there \
         is nothing left to link"
    } else {
        "the copy on the destination is not there, so removing this row would lose the task"
    })
}
