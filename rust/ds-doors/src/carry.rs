//! `ds work-order carry-over` (`core/work_orders/carry_over.py`): move out-of-scope open tasks to a
//! new, linked work order and record the split on both. The original is not closed.
//!
//! The order of the writes is Python's, because a failure part way leaves a state the advice in
//! the document describes: the new work order (`work_order.created`, projected), then for each
//! task a re-created task (`task.created`, projected, no criterion floor: it is a move) and the
//! original's `task.deleted` event (projected), then the `carry_over` report artifact on the
//! original and on the new work order.
//!
//! A failure of the database after the first write is a traceback in Python (exit 1, nothing on
//! standard output). The port cannot print a traceback and must not decline after writing, since
//! Python would then run the carry-over a second time: it answers with an `ok: false` document
//! naming the work order that was created, which is the one divergence.

use ds_authority::artifacts;
use ds_authority::pytext;
use rusqlite::OptionalExtension;
use serde_json::{json, Value};

use crate::create::{self, NewTask, NewWorkOrder};
use crate::emit::{self, sdlc_trace};
use crate::{exc_text, open, sqlite_exc_text, DoorError, Env, Result};

const CARRY_KIND: &str = "report";
const CARRY_KEY: &str = "carry_over";
const MIN_REASON: usize = 20;

/// `_recovery_advice`: what the operator can do once the tasks have already moved.
fn recovery_advice(
    work_order_id: &str,
    new_wo_id: &str,
    stored_from: bool,
    detail: &str,
) -> String {
    let head = format!(
        "The tasks were moved to {new_wo_id} but {detail}. The close gate reads the carry-over \
         record to exempt them, so {work_order_id} would refuse to close with the work already \
         gone."
    );
    if stored_from {
        format!(
            "{head} The record DID land on {work_order_id}, so its close is not blocked -- what \
             is missing is the back-link on {new_wo_id}, which leaves that work order without \
             provenance. Record it with `ds work-order add-task {new_wo_id} --title \"...\"` \
             context, or re-run once the authority accepts writes and pass the same task ids; \
             the original side is an upsert and will not duplicate."
        )
    } else {
        format!(
            "{head} DO NOT re-run this command: the tasks are already deleted from \
             {work_order_id}, so a re-run either reports them as not-open or creates a second \
             work order and duplicates them. The tasks exist on {new_wo_id} and that work order \
             is usable now. To close {work_order_id}, either finish the remaining tasks and let \
             tasks_done pass on its own, or record why with `ds work-order close \
             {work_order_id} --accept-structure \"<reason>\"` once the authority is writable."
        )
    }
}

struct OpenTask {
    task_id: String,
    title: String,
    description: Option<String>,
    acceptance_criteria: Option<String>,
}

/// `_emit_task_deleted`: the event that removes the task from the original work order, then the
/// projection tick. False when the event could not be written (no tick then).
#[allow(clippy::too_many_arguments)]
fn emit_task_deleted(
    env: &Env,
    task_id: &str,
    work_order_id: &str,
    project_id: &Option<String>,
    milestone_id: &Option<String>,
    now: &str,
    carried_to: &str,
) -> bool {
    let opt = |v: &Option<String>| v.as_ref().map(|s| json!(s)).unwrap_or(Value::Null);
    let trace = sdlc_trace(
        &[
            ("project_id", opt(project_id)),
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
            "deletion_context": "carried_to_another_work_order",
            "carried_to": carried_to,
        }),
        "info",
        trace,
        now,
    );
    if emit::spool_event(env, &envelope).is_err() {
        return false;
    }
    emit::sync_tick(env);
    true
}

/// `carry_over`: the document the command prints.
pub fn carry_over(
    env: &Env,
    work_order_id: &str,
    task_ids: &[String],
    reason: &str,
    title: &str,
) -> Result<Value> {
    let text = pytext::strip(reason);
    if text.chars().count() < MIN_REASON {
        return Ok(json!({
            "ok": false,
            "error": "A carry-over needs a reason a later reader can weigh: what changed about \
                      the scope, or how the work order was mis-scoped when authored. \
                      Carry-over is not for moving work you would rather do later \u{2014} switch \
                      work orders instead (`ds work-order next`).",
        }));
    }
    if task_ids.is_empty() {
        return Ok(json!({"ok": false, "error": "No tasks named to carry over."}));
    }
    if !env.db.exists() {
        return Err(DoorError::Runtime(
            "Dream Studio SQLite authority is missing. Run `ds migrate init` first.".into(),
        ));
    }

    let conn = open(env)?;
    type Wo = (
        Option<String>,
        Option<String>,
        Option<String>,
        Option<String>,
    );
    let wo: Option<Wo> = conn
        .query_row(
            "SELECT project_id, milestone_id, work_order_type, title FROM business_work_orders \
             WHERE work_order_id = ?",
            [work_order_id],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
        )
        .optional()?;
    let Some((project_id, milestone_id, work_order_type, wo_title)) = wo else {
        return Ok(json!({
            "ok": false,
            "error": format!("Work order not found: {work_order_id}"),
        }));
    };
    let open_tasks: Vec<OpenTask> = {
        let mut stmt = conn.prepare(
            "SELECT task_id, title, description, acceptance_criteria FROM business_tasks \
             WHERE work_order_id = ? AND status NOT IN ('complete', 'cancelled', 'deleted')",
        )?;
        let rows = stmt.query_map([work_order_id], |r| {
            Ok(OpenTask {
                task_id: r.get(0)?,
                title: r.get(1)?,
                description: r.get(2)?,
                acceptance_criteria: r.get(3)?,
            })
        })?;
        rows.collect::<std::result::Result<_, _>>()?
    };
    let total: i64 = conn.query_row(
        "SELECT COUNT(*) FROM business_tasks WHERE work_order_id = ?",
        [work_order_id],
        |r| r.get(0),
    )?;
    drop(conn);

    let unknown: Vec<&str> = task_ids
        .iter()
        .map(String::as_str)
        .filter(|t| !open_tasks.iter().any(|o| o.task_id == *t))
        .collect();
    if !unknown.is_empty() {
        return Ok(json!({
            "ok": false,
            "error": format!(
                "Not open tasks on this work order: {}. A completed task cannot be carried \
                 \u{2014} it already happened here.",
                unknown.join(", ")
            ),
        }));
    }
    if task_ids.len() as i64 >= total {
        return Ok(json!({
            "ok": false,
            "error": format!(
                "This would carry away all {total} task(s), leaving nothing to close at. That is \
                 not a re-scope, it is an abandonment \u{2014} and closing the original afterwards \
                 would assert that work happened here when none did. Re-title this work order \
                 instead, or block it with a reason (`ds work-order block {work_order_id} \
                 --reason ...`)."
            ),
        }));
    }

    let now = env.now();
    let project = project_id.clone().unwrap_or_default();
    let description = format!(
        "Carried out of work order {work_order_id} on {} because the scope changed.\n\nReason \
         given: {text}\n\nThese tasks were authored on {} and turned out to belong to different \
         work. The original was closed at its true scope; this work order holds the remainder.",
        now.chars().take(10).collect::<String>(),
        wo_title
            .as_deref()
            .map(pytext::repr_str)
            .unwrap_or_else(|| "None".into()),
    );
    let created = create::create_work_order(
        env,
        &NewWorkOrder {
            project_id: &project,
            milestone_id: milestone_id.as_deref(),
            title,
            description: &description,
            work_order_type: work_order_type.as_deref(),
            priority: create::DEFAULT_PRIORITY,
            originating_symptom: None,
            module_boundary: None,
            actor: None,
        },
    )?;
    if !crate::is_ok(&created) {
        return Ok(created);
    }
    let new_wo_id = created["work_order_id"].as_str().unwrap_or("").to_string();

    // From here on the authority has been written: no `Err` may escape (see the module note).
    match finish(
        env,
        work_order_id,
        task_ids,
        text,
        &now,
        &new_wo_id,
        &project_id,
        &milestone_id,
        &open_tasks,
        total,
    ) {
        Ok(doc) => Ok(doc),
        Err(e) => Ok(json!({
            "ok": false,
            "error": format!("The carry-over stopped part way ({e}); work order {new_wo_id} was created."),
            "partial_work_order": new_wo_id,
        })),
    }
}

#[allow(clippy::too_many_arguments)]
fn finish(
    env: &Env,
    work_order_id: &str,
    task_ids: &[String],
    text: &str,
    now: &str,
    new_wo_id: &str,
    project_id: &Option<String>,
    milestone_id: &Option<String>,
    open_tasks: &[OpenTask],
    total: i64,
) -> Result<Value> {
    let project = project_id.clone().unwrap_or_default();
    let mut moved: Vec<Value> = Vec::new();
    let mut unrecorded: Vec<String> = Vec::new();
    for task_id in task_ids {
        let row = open_tasks
            .iter()
            .find(|o| &o.task_id == task_id)
            .expect("checked above");
        let made = create::create_task(
            env,
            &NewTask {
                work_order_id: new_wo_id,
                project_id: &project,
                title: &row.title,
                description: row.description.as_deref().unwrap_or(""),
                acceptance_criteria: row.acceptance_criteria.as_deref(),
                why: None,
                carried_from: Some(task_id),
                actor: None,
            },
        )?;
        if !crate::is_ok(&made) {
            // Unreachable for a move (the criterion floor does not apply); Python formats the
            // dict with `repr`, which is not carried.
            return Ok(json!({
                "ok": false,
                "error": format!("Could not re-create task {task_id} on {new_wo_id}: {made}"),
                "partial_work_order": new_wo_id,
            }));
        }
        moved.push(json!({
            "from_task_id": task_id,
            "to_task_id": made["task_id"],
            "title": row.title,
        }));
        if !emit_task_deleted(
            env,
            task_id,
            work_order_id,
            project_id,
            milestone_id,
            now,
            new_wo_id,
        ) {
            unrecorded.push(task_id.clone());
        }
    }

    let record = crate::render(&json!({
        "reason": text,
        "carried_to": new_wo_id,
        "carried_from": work_order_id,
        "moved": moved,
        "recorded_at": now,
    }));
    let stored = (|| -> std::result::Result<(bool, bool), String> {
        let conn = open(env).map_err(|e| match e {
            DoorError::Sqlite(e) => sqlite_exc_text(&e),
            other => exc_text("RuntimeError", &other.to_string()),
        })?;
        let stamp = env.now();
        let put = |wo: &str| {
            artifacts::set_wo_artifact(&conn, wo, CARRY_KIND, &record, CARRY_KEY, &stamp, None)
                .map_err(|e| match e {
                    ds_authority::AuthorityError::Sqlite(e) => sqlite_exc_text(&e),
                    other => exc_text("RuntimeError", &other.to_string()),
                })
        };
        let from = put(work_order_id)?;
        let to = put(new_wo_id)?;
        Ok((from, to))
    })();
    let (stored_from, stored_to) = match stored {
        Ok(pair) => pair,
        Err(exc) => {
            return Ok(json!({
                "ok": false,
                "error": recovery_advice(
                    work_order_id,
                    new_wo_id,
                    false,
                    &format!("the split could not be recorded ({exc})"),
                ),
                "carried_to": new_wo_id,
                "moved": moved,
                "recoverable_by_rerun": false,
            }));
        }
    };
    if !(stored_from && stored_to) {
        let detail = if stored_from {
            "the record did not land on the new work order"
        } else {
            "this authority's schema predates the artifact table"
        };
        return Ok(json!({
            "ok": false,
            "error": recovery_advice(work_order_id, new_wo_id, stored_from, detail),
            "carried_to": new_wo_id,
            "moved": moved,
            "recoverable_by_rerun": false,
        }));
    }

    let mut doc = json!({
        "ok": true,
        "work_order_id": work_order_id,
        "carried_to": new_wo_id,
        "moved": moved,
        "remaining_tasks": total - task_ids.len() as i64,
        "next_command": format!("ds work-order close {work_order_id}"),
    });
    if !unrecorded.is_empty() {
        doc["warnings"] = json!([format!(
            "task.deleted could not be recorded for {} moved task(s) ({}); the carry record on \
             the work order still exempts them at close, but their rows on the original will \
             look open until the event is written. Do not re-run the carry: it would duplicate \
             them.",
            unrecorded.len(),
            unrecorded.join(", ")
        )]);
        doc["unrecorded_deletions"] = json!(unrecorded);
    }
    Ok(doc)
}

/// What `_work_order_carry_over` prints after an `ok` document.
pub fn closing_note(doc: &Value) -> String {
    let moved = doc["moved"].as_array().map_or(0, Vec::len);
    let to: String = doc["carried_to"]
        .as_str()
        .unwrap_or("")
        .chars()
        .take(8)
        .collect();
    format!(
        "\nCarried {moved} task(s) to {to}; {} remain here.\nThe original is NOT closed. Close \
         it through the normal gates:\n  {}\n",
        doc["remaining_tasks"],
        doc["next_command"].as_str().unwrap_or(""),
    )
}
