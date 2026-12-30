//! `ds work-order carry-over` (`core/work_orders/carry_over.py`): move out-of-scope open tasks to a
//! new, linked work order and record the split on both. The original is not closed.
//!
//! The order of the writes is Python's, because a failure part way leaves a state the advice in
//! the document describes: the new work order (`work_order.created`, projected), then for each
//! task a re-created task (`task.created`, projected, no criterion floor: it is a move), the
//! original's `task.deleted` event (projected) and the `carry_over` report artifact on the
//! original and on the new work order, written after EACH task so that it is never behind a
//! deletion.
//!
//! All of it runs under the carry lock (`<authority>.carry.lock`, one holder at a time, taken by
//! the operating system on the file Python's `core.verified_runs.filelock` takes): the refusal of
//! a second carry reads the record and writes it long after, so two carries of one task must not
//! interleave, whichever language runs them.
//!
//! A failure of the database after the first write is a traceback in Python (exit 1, nothing on
//! standard output) wherever Python does not catch it. The port cannot print a traceback and must
//! not decline after writing, since Python would then run the carry-over a second time: it answers
//! with an `ok: false` document naming the work order that was created, which is the one
//! divergence. The other is the text of an operating-system failure to open or lock the lock file
//! (Python quotes `[Errno N]`, Rust the system message); the refusal is the same document.

use std::collections::{BTreeSet, HashMap, HashSet};
use std::fs::{File, OpenOptions, TryLockError};
use std::path::Path;
use std::time::{Duration, Instant};

use ds_authority::artifacts;
use ds_authority::error::{py_exception_class, py_message};
use ds_authority::pytext;
use rusqlite::OptionalExtension;
use serde_json::{json, Map, Value};

use crate::carry_stuck::{
    carry_records, find_stuck_carries, text as nonempty, why_not_repairable, CARRY_KEY, CARRY_KIND,
};
use crate::create::{self, NewTask, NewWorkOrder};
use crate::emit::{self, sdlc_trace};
use crate::{is_ok, open, DoorError, Env, Result};

const MIN_REASON: usize = 20;

/// How long a carry waits for another one to let go (`_LOCK_WAIT_SECONDS`).
const LOCK_WAIT: Duration = Duration::from_secs(60);
/// `filelock.exclusive` polls this often.
const LOCK_POLL: Duration = Duration::from_millis(50);

/// `_carry_lock`: the carry lock, held until it is dropped.
struct CarryLock(File);

impl Drop for CarryLock {
    fn drop(&mut self) {
        // Closing the file releases it too; the explicit call is what Windows wants.
        let _ = self.0.unlock();
    }
}

/// `filelock.exclusive` on `<authority>.carry.lock`: the sentence `CarryBusy` is built from when
/// the lock cannot be had.
fn take_lock(db: &Path, wait: Duration) -> std::result::Result<CarryLock, String> {
    let mut name = db.file_name().unwrap_or_default().to_os_string();
    name.push(".carry.lock");
    let lock = db.with_file_name(name);
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(&lock)
        .map_err(|e| format!("cannot open {}: {e}", lock.display()))?;
    let deadline = Instant::now() + wait;
    loop {
        match file.try_lock() {
            Ok(()) => return Ok(CarryLock(file)),
            Err(TryLockError::WouldBlock) => {}
            Err(TryLockError::Error(e)) => {
                return Err(format!("cannot lock {}: {e}", lock.display()));
            }
        }
        if Instant::now() > deadline {
            return Err(format!(
                "{} is held by another process that is still running",
                lock.display()
            ));
        }
        std::thread::sleep(LOCK_POLL);
    }
}

/// `_record_failure_advice`: what is true after the carry record could not be written, and the
/// command that fixes it. A cause is `None` when that side's record landed; the task is not deleted
/// from the source until both have, so in every state it still reads open there.
pub fn record_failure_advice(
    work_order_id: &str,
    new_wo_id: &str,
    task_id: &str,
    source_cause: Option<&str>,
    destination_cause: Option<&str>,
    unmoved: &[String],
) -> String {
    let close = format!(
        "The close gate reads the carry-over record on {work_order_id} to exempt carried tasks, \
         so {work_order_id} will refuse to close until that record exists."
    );
    let tail = if unmoved.is_empty() {
        String::new()
    } else {
        format!(
            " The carry stopped there: {} were NOT moved and are still open on {work_order_id}; \
             carry them once this is repaired.",
            unmoved.join(", ")
        )
    };
    match (source_cause, destination_cause) {
        (Some(source), Some(destination)) => {
            let both_refused =
                if source.contains("returned False") && destination.contains("returned False") {
                    " This authority's schema predates the artifact table."
                } else {
                    ""
                };
            let and_more = if unmoved.is_empty() {
                String::new()
            } else {
                format!(" and {}", unmoved.join(", "))
            };
            format!(
                "The task {task_id} was copied to {new_wo_id} but the split could not be recorded \
                 on either work order: {work_order_id}: {source}; {new_wo_id}: \
                 {destination}.{both_refused} Nothing was recorded and the task still reads \
                 open on {work_order_id}. {close} Once the authority accepts writes, re-run this \
                 carry-over naming {task_id}{and_more}: the copy already on {new_wo_id} is \
                 recognised and adopted, so it is not copied again."
            )
        }
        (None, Some(destination)) => format!(
            "The task {task_id} was copied to {new_wo_id} and the carry-over record DID land on \
             {work_order_id}, so its close is not blocked -- what is missing is the back-link \
             on {new_wo_id} ({destination}), which leaves that work order without \
             provenance. The task still reads open on {work_order_id}. Repair it with \
             `ds work-order carry-repair --apply`, which writes the back-link and marks the \
             task moved; naming the task in another carry-over is refused as already \
             carried.{tail}"
        ),
        (source, None) => format!(
            "The task {task_id} was copied to {new_wo_id} and the record DID land there, but the \
             record on {work_order_id} did not ({}). The task still reads open on \
             {work_order_id}. {close} Repair it with \
             `ds work-order carry-repair --apply --include-unrecorded`, which writes the record \
             from the one on {new_wo_id} and marks the task moved; naming the task in another \
             carry-over is refused as already carried.{tail}",
            source.unwrap_or("")
        ),
    }
}

/// `_partial_advice`: what a carry that stopped partway left behind, and how to finish it.
pub fn partial_advice(
    work_order_id: &str,
    new_wo_id: &str,
    task_id: &str,
    made_repr: &str,
    moved: &[Value],
    unmoved: &[String],
) -> String {
    let head = format!("Could not re-create task {task_id} on {new_wo_id}: {made_repr}.");
    if moved.is_empty() {
        return format!(
            "{head} Nothing was moved, so nothing is recorded and {work_order_id} is unchanged; \
             {new_wo_id} is an empty work order left behind and can be ignored. Retry once the \
             cause is fixed."
        );
    }
    let done = moved
        .iter()
        .map(|m| m["from_task_id"].as_str().unwrap_or(""))
        .collect::<Vec<_>>()
        .join(", ");
    format!(
        "{head} {} task(s) had already moved to {new_wo_id} and are recorded on both work \
         orders: {done}. {new_wo_id} is therefore a PARTIAL destination, not an empty one. \
         Naming any of those again is refused as already carried, with this work order's id. To \
         finish, carry only what did not move ({}); that creates a second work order, so if one \
         destination is wanted, add the remainder to {new_wo_id} with `ds work-order add-task` \
         instead.",
        moved.len(),
        unmoved.join(", ")
    )
}

/// `repr` of the dict Python formats into the advice: a document from `create_task`, or the
/// `{'ok': False, 'error': ...}` a raise is turned into.
pub fn py_repr(v: &Value) -> String {
    match v {
        Value::Null => "None".into(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        Value::Number(n) => n.to_string(),
        Value::String(s) => pytext::repr_str(s),
        Value::Array(a) => format!("[{}]", a.iter().map(py_repr).collect::<Vec<_>>().join(", ")),
        Value::Object(o) => format!(
            "{{{}}}",
            o.iter()
                .map(|(k, v)| format!("{}: {}", pytext::repr_str(k), py_repr(v)))
                .collect::<Vec<_>>()
                .join(", ")
        ),
    }
}

/// `f"{type(exc).__name__}: {exc}"`.
fn exc_line(e: &DoorError) -> String {
    match e {
        DoorError::Sqlite(e) => format!("{}: {}", py_exception_class(e), py_message(e)),
        DoorError::Authority(ds_authority::AuthorityError::Sqlite(e)) => {
            format!("{}: {}", py_exception_class(e), py_message(e))
        }
        other => format!("RuntimeError: {other}"),
    }
}

struct OpenTask {
    task_id: String,
    title: String,
    description: Option<String>,
    acceptance_criteria: Option<String>,
}

/// `_emit_task_deleted`: the event that removes the task from the original work order, then the
/// projection tick. False when the event could not be written (no tick then). The timestamp is
/// taken here, after the new work order and its tasks have each ticked the projection: an event
/// stamped earlier lands behind the cursor and is never projected.
fn emit_task_deleted(
    env: &Env,
    task_id: &str,
    work_order_id: &str,
    project_id: &Option<String>,
    milestone_id: &Option<String>,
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
        &env.now(),
    );
    if emit::spool_event(env, &envelope).is_err() {
        return false;
    }
    emit::sync_tick(env);
    true
}

/// `_carry_payload`: the parsed `carry_over` report of a work order, `{}` when there is none, it
/// is not JSON or it is not an object.
fn carry_payload(env: &Env, work_order_id: &str) -> Map<String, Value> {
    let Ok(conn) = open(env) else {
        return Map::new();
    };
    let Ok(Some(raw)) = artifacts::get_wo_artifact(&conn, work_order_id, CARRY_KIND, CARRY_KEY)
    else {
        return Map::new();
    };
    match serde_json::from_str::<Value>(&raw) {
        Ok(Value::Object(m)) => m,
        _ => Map::new(),
    }
}

/// Python truthiness of a JSON value, as `x.get("k") or ""` reads it.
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

/// `payload.get(key) or ""`.
fn or_empty(payload: &Map<String, Value>, key: &str) -> Value {
    match payload.get(key) {
        Some(v) if truthy(v) => v.clone(),
        _ => json!(""),
    }
}

/// The entries of a record's `moved` that are dicts naming a task (`from_task_id` truthy).
fn moved_entries(payload: &Map<String, Value>) -> Vec<&Map<String, Value>> {
    payload
        .get("moved")
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(Value::as_object)
                .filter(|e| e.get("from_task_id").is_some_and(truthy))
                .collect()
        })
        .unwrap_or_default()
}

/// `carried_destinations`: task id -> the work order it was carried to, as the work order
/// recorded it (an entry with no destination of its own falls back to the record's top-level
/// `carried_to`).
fn carried_destinations(env: &Env, work_order_id: &str) -> HashMap<String, String> {
    let payload = carry_payload(env, work_order_id);
    let fallback = or_empty(&payload, "carried_to");
    let text = |v: &Value| match v {
        Value::String(s) => s.clone(),
        other => other.to_string(),
    };
    moved_entries(&payload)
        .into_iter()
        .map(|e| {
            let dest = match e.get("carried_to") {
                Some(v) if truthy(v) => text(v),
                _ => text(&fallback),
            };
            (text(&e["from_task_id"]), dest)
        })
        .collect()
}

/// `_recorded_destinations`: `carried_destinations` and also what any other record says about this
/// work order's tasks. A record on the destination alone (the source's write failed or was
/// overwritten) still means the task was copied. A task is matched by its own id, not by a record's
/// `carried_from`: a work order carried TO and then FROM keeps both kinds of entry in its one record.
fn recorded_destinations(env: &Env, work_order_id: &str) -> Result<HashMap<String, String>> {
    let mut found = carried_destinations(env, work_order_id);
    let conn = open(env)?;
    let own: HashSet<String> = {
        let mut stmt =
            conn.prepare("SELECT task_id FROM business_tasks WHERE work_order_id = ?")?;
        let rows = stmt.query_map([work_order_id], |r| r.get::<_, String>(0))?;
        rows.collect::<std::result::Result<_, _>>()?
    };
    for (stored_on, payload) in carry_records(&conn) {
        for entry in moved_entries(&payload) {
            let Some(task) = nonempty(entry.get("from_task_id")) else {
                continue;
            };
            if own.contains(&task) {
                let dest = nonempty(entry.get("carried_to")).unwrap_or_else(|| stored_on.clone());
                found.entry(task).or_insert(dest);
            }
        }
    }
    Ok(found)
}

/// How the description of every work order a carry creates begins: the only mark a destination has
/// before any record names it, shared by the carry that writes it and the retry that looks for it.
fn carried_description_prefix(work_order_id: &str) -> String {
    format!("Carried out of work order {work_order_id} on ")
}

/// `_orphan_copies`: the copies an interrupted carry made and never recorded, as (task carried,
/// copy's id, copy's work order). A process killed after `create_task` and before the record
/// leaves the task on the destination and open on the source with nothing naming either. The copy
/// is recognised by where it is (a work order whose description says it was carried out of this
/// one), what it is (the same title, description and criterion) and that no carry record names it.
fn orphan_copies(
    env: &Env,
    work_order_id: &str,
    task_ids: &[String],
    open_tasks: &[OpenTask],
) -> Result<Vec<(String, String, String)>> {
    // A copy whose event reached the spool but was never projected is not a row yet.
    emit::sync_tick(env);
    let prefix = carried_description_prefix(work_order_id);
    type Copy = (String, String, String, Option<String>, Option<String>);
    let mut free: Vec<Copy> = {
        let conn = open(env)?;
        let named: HashSet<String> = carry_records(&conn)
            .iter()
            .flat_map(|(_, payload)| {
                payload
                    .get("moved")
                    .and_then(Value::as_array)
                    .into_iter()
                    .flatten()
                    .filter_map(Value::as_object)
                    .filter_map(|e| nonempty(e.get("to_task_id")))
                    .collect::<Vec<_>>()
            })
            .collect();
        let mut stmt = conn.prepare(
            "SELECT t.task_id, t.work_order_id, t.title, t.description, t.acceptance_criteria \
             FROM business_tasks t JOIN business_work_orders w ON w.work_order_id = t.work_order_id \
             WHERE substr(w.description, 1, ?) = ? AND t.status NOT IN ('deleted', 'cancelled') \
             ORDER BY t.created_at, t.task_id",
        )?;
        let rows = stmt.query_map(
            rusqlite::params![prefix.chars().count() as i64, prefix],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, Option<String>>(3)?,
                    r.get::<_, Option<String>>(4)?,
                ))
            },
        )?;
        rows.collect::<std::result::Result<Vec<Copy>, _>>()?
            .into_iter()
            .filter(|c| !named.contains(&c.0))
            .collect()
    };
    let mut found = Vec::new();
    for task_id in task_ids {
        let original = open_tasks
            .iter()
            .find(|o| &o.task_id == task_id)
            .expect("checked above");
        let same = |c: &Copy| {
            c.2 == original.title
                && c.3.as_deref().unwrap_or("") == original.description.as_deref().unwrap_or("")
                && c.4.as_deref().unwrap_or("")
                    == original.acceptance_criteria.as_deref().unwrap_or("")
        };
        if let Some(at) = free.iter().position(same) {
            let copy = free.remove(at);
            found.push((task_id.clone(), copy.0, copy.1));
        }
    }
    Ok(found)
}

/// `carry_over`: the document the command prints.
pub fn carry_over(
    env: &Env,
    work_order_id: &str,
    task_ids: &[String],
    reason: &str,
    title: &str,
) -> Result<Value> {
    carry_over_waiting(env, work_order_id, task_ids, reason, title, LOCK_WAIT)
}

/// What re-creates a task on the new work order: `create::create_task`, except in a test that
/// needs a move to fail (Python's `create_task` cannot be made to fail on a home alone, and its own
/// test of the partial carry replaces it for the same reason).
pub type CreateTask<'a> = dyn Fn(&Env, &NewTask<'_>) -> Result<Value> + 'a;

/// `carry_over` with the time it will wait for the carry lock named, so a test need not wait a
/// minute to see a held lock refused.
pub fn carry_over_waiting(
    env: &Env,
    work_order_id: &str,
    task_ids: &[String],
    reason: &str,
    title: &str,
    lock_wait: Duration,
) -> Result<Value> {
    carry_over_using(
        env,
        work_order_id,
        task_ids,
        reason,
        title,
        lock_wait,
        &create::create_task,
    )
}

/// `carry_over` with the lock wait and the task creation named.
pub fn carry_over_using(
    env: &Env,
    work_order_id: &str,
    task_ids: &[String],
    reason: &str,
    title: &str,
    lock_wait: Duration,
    create_task: &CreateTask<'_>,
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
    // The same id named twice is one task: carried twice it would be created twice.
    let mut seen = std::collections::HashSet::new();
    let task_ids: Vec<String> = task_ids
        .iter()
        .filter(|t| seen.insert(t.as_str()))
        .cloned()
        .collect();
    if !env.db.exists() {
        return Err(DoorError::Runtime(
            "Dream Studio SQLite authority is missing. Run `ds migrate init` first.".into(),
        ));
    }
    // A carry of a work order whose type Rust leaves to Python is declined before the lock file is
    // made: a declined line leaves the home as it found it. Read without the lock, which only
    // decides who answers; the answer is worked out again under it.
    if let Ok(Ok(planned)) = plan(env, work_order_id, &task_ids) {
        create::left_to_python_unless_builtin(planned.work_order_type.as_deref())?;
    }
    let _lock = match take_lock(&env.db, lock_wait) {
        Ok(lock) => lock,
        Err(why) => {
            return Ok(json!({
                "ok": false,
                "error": format!("another carry-over is in progress: {why}"),
            }));
        }
    };
    carry_locked(env, work_order_id, &task_ids, text, title, create_task)
}

/// `_carry_locked`: the carry itself, with the carry lock held so that its checks and its writes
/// are one unit.
fn carry_locked(
    env: &Env,
    work_order_id: &str,
    task_ids: &[String],
    text: &str,
    title: &str,
    create_task: &CreateTask<'_>,
) -> Result<Value> {
    match plan(env, work_order_id, task_ids)? {
        Err(refusal) => Ok(refusal),
        Ok(plan) => execute(env, work_order_id, task_ids, text, title, create_task, plan),
    }
}

/// What a carry is about to move, read from the authority.
struct Plan {
    project_id: Option<String>,
    milestone_id: Option<String>,
    work_order_type: Option<String>,
    wo_title: Option<String>,
    open_tasks: Vec<OpenTask>,
    total: i64,
}

/// The reading half of `_carry_locked`: the work order, its tasks and the carry record, then
/// every refusal that can be made from them. `Err` is the refusal's document. It writes nothing.
fn plan(
    env: &Env,
    work_order_id: &str,
    task_ids: &[String],
) -> Result<std::result::Result<Plan, Value>> {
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
        return Ok(Err(json!({
            "ok": false,
            "error": format!("Work order not found: {work_order_id}"),
        })));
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
    // A task carried out earlier reads 'deleted' and is not something that "remains": counting
    // it would let a second carry empty the work order past the something-must-remain check.
    let total: i64 = conn.query_row(
        "SELECT COUNT(*) FROM business_tasks WHERE work_order_id = ? AND status != 'deleted'",
        [work_order_id],
        |r| r.get(0),
    )?;
    let status_of: HashMap<String, String> = {
        let mut stmt =
            conn.prepare("SELECT task_id, status FROM business_tasks WHERE work_order_id = ?")?;
        let rows = stmt.query_map([work_order_id], |r| {
            Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
        })?;
        rows.collect::<std::result::Result<_, _>>()?
    };
    drop(conn);

    // A TASK LIVES ON ONE WORK ORDER. The carry record is the authority for "already carried",
    // not the task row, which reads 'deleted' only once the projection has applied the event.
    //
    // THE DESTINATION'S RECORD COUNTS TOO: a carry whose write to the source failed leaves the task
    // named by the destination's record alone.
    let already = recorded_destinations(env, work_order_id)?;
    let repeated: Vec<(&String, &String)> = task_ids
        .iter()
        .filter_map(|t| already.get(t).map(|d| (t, d)))
        .collect();
    if !repeated.is_empty() {
        let named = repeated
            .iter()
            .map(|(t, d)| {
                let dest = if d.is_empty() {
                    "another work order"
                } else {
                    d.as_str()
                };
                format!("{t} -> {dest}")
            })
            .collect::<Vec<_>>()
            .join("; ");
        let mut map = Map::new();
        for (t, d) in &repeated {
            map.insert((*t).clone(), json!(d));
        }
        // A repeat is usually a finished carry. When it is not, say what `carry-repair` will really
        // do with each task: a command is named only for a task it will finish.
        let unfinished: Vec<_> = find_stuck_carries(env)
            .into_iter()
            .filter(|i| repeated.iter().any(|(t, _)| **t == i.task_id))
            .collect();
        let fixable: Vec<_> = unfinished
            .iter()
            .filter(|i| why_not_repairable(i).is_none())
            .collect();
        let mut finish = String::new();
        if !fixable.is_empty() {
            let flag = if fixable.iter().any(|i| i.only_destination_record) {
                " --include-unrecorded"
            } else {
                ""
            };
            finish.push_str(&format!(
                " {} still reads open here or has no record here, so the carry is unfinished: \
                 `ds work-order carry-repair --apply{flag}` finishes it.",
                fixable
                    .iter()
                    .map(|i| i.task_id.as_str())
                    .collect::<Vec<_>>()
                    .join(", ")
            ));
        }
        for item in &unfinished {
            let Some(why) = why_not_repairable(item) else {
                continue;
            };
            let task = &item.task_id;
            // ONLY WHAT CLEARS THE REPORT IS NAMED: completing the row here is what makes it stop
            // being reported; re-creating the task on the destination does not.
            let remedy = if item.status != "deleted" {
                format!(
                    "the row here is the only copy left, so finish the work on it here and mark \
                     it done with `ds work-order task-done {} {task}`; carry-repair stops \
                     reporting it once it is complete",
                    item.work_order_id
                )
            } else {
                "nothing recovers it, because the row here is deleted and the copy is gone; it \
                 stays listed as a record of the loss, and if the work is still wanted it has to \
                 be filed again as a new task"
                    .to_string()
            };
            finish.push_str(&format!(
                " {task} is unfinished and carry-repair will not touch it ({why}); {remedy}."
            ));
        }
        return Ok(Err(json!({
            "ok": false,
            "error": format!(
                "Already carried out of this work order: {named}. A task lives on one work \
                 order, so it cannot be carried a second time from here. If the scope changed \
                 again, carry the copy from the work order it went to (`ds work-order tasks \
                 <that work order>`).{finish}"
            ),
            "already_carried": Value::Object(map),
        })));
    }

    let unknown: Vec<&str> = task_ids
        .iter()
        .map(String::as_str)
        .filter(|t| !open_tasks.iter().any(|o| o.task_id == *t))
        .collect();
    if !unknown.is_empty() {
        let named = unknown
            .iter()
            .map(|t| {
                format!(
                    "{t} ({})",
                    status_of
                        .get(*t)
                        .map(String::as_str)
                        .unwrap_or("not on this work order")
                )
            })
            .collect::<Vec<_>>()
            .join(", ");
        return Ok(Err(json!({
            "ok": false,
            "error": format!(
                "Not open tasks on this work order: {named}. A task that is complete or \
                 cancelled cannot be carried; one that reads 'deleted' with no carry record was \
                 removed some other way, and `ds work-order tasks {work_order_id}` shows what \
                 each one is."
            ),
        })));
    }
    if task_ids.len() as i64 >= total {
        return Ok(Err(json!({
            "ok": false,
            "error": format!(
                "This would carry away all {total} task(s), leaving nothing to close at. That is \
                 not a re-scope, it is an abandonment \u{2014} and closing the original afterwards \
                 would assert that work happened here when none did. Re-title this work order \
                 instead, or block it with a reason (`ds work-order block {work_order_id} \
                 --reason ...`)."
            ),
        })));
    }

    Ok(Ok(Plan {
        project_id,
        milestone_id,
        work_order_type,
        wo_title,
        open_tasks,
        total,
    }))
}

/// The writing half of `_carry_locked`, with the carry lock held.
fn execute(
    env: &Env,
    work_order_id: &str,
    task_ids: &[String],
    text: &str,
    title: &str,
    create_task: &CreateTask<'_>,
    plan: Plan,
) -> Result<Value> {
    let Plan {
        project_id,
        milestone_id,
        work_order_type,
        wo_title,
        open_tasks,
        total,
    } = plan;

    let now = env.now();
    let project = project_id.clone().unwrap_or_default();
    // A RETRY RESUMES AN INTERRUPTED CARRY: the copies found are adopted, and their work order is
    // the destination (no second work order is made for the same carry).
    let orphans = orphan_copies(env, work_order_id, task_ids, &open_tasks)?;
    let new_wo_id = if orphans.is_empty() {
        let description = format!(
            "{}{} because the scope changed.\n\nReason given: {text}\n\nThese tasks were \
             authored on {} and turned out to belong to different work. The original was closed \
             at its true scope; this work order holds the remainder.",
            carried_description_prefix(work_order_id),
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
        if !is_ok(&created) {
            return Ok(created);
        }
        created["work_order_id"].as_str().unwrap_or("").to_string()
    } else {
        // the work order holding most of the copies, the first by id on a tie
        let holders: Vec<&String> = orphans.iter().map(|o| &o.2).collect();
        let mut best: Option<&String> = None;
        let mut best_count = 0;
        for holder in holders.iter().copied().collect::<BTreeSet<_>>() {
            let count = holders.iter().filter(|h| **h == holder).count();
            if count > best_count {
                best = Some(holder);
                best_count = count;
            }
        }
        best.cloned().unwrap_or_default()
    };

    // From here on the authority has been written: no `Err` may escape (see the module note).
    let ctx = Carry {
        env,
        work_order_id,
        new_wo_id: &new_wo_id,
        task_ids,
        text,
        now: &now,
        project_id: &project_id,
        milestone_id: &milestone_id,
        open_tasks: &open_tasks,
        orphans: &orphans,
        total,
        create_task,
    };
    match ctx.run() {
        Ok(doc) => Ok(doc),
        Err(e) => Ok(json!({
            "ok": false,
            "error": format!(
                "The carry-over stopped part way ({e}); work order {new_wo_id} was created."
            ),
            "partial_work_order": new_wo_id,
        })),
    }
}

/// What the moving of the tasks needs once the new work order exists.
struct Carry<'a> {
    env: &'a Env,
    work_order_id: &'a str,
    new_wo_id: &'a str,
    task_ids: &'a [String],
    text: &'a str,
    now: &'a str,
    project_id: &'a Option<String>,
    milestone_id: &'a Option<String>,
    open_tasks: &'a [OpenTask],
    orphans: &'a [(String, String, String)],
    total: i64,
    create_task: &'a CreateTask<'a>,
}

impl Carry<'_> {
    /// `_record`: the carry record for the entries given, stored on a work order whose
    /// `carried_to` is as named.
    fn record(&self, entries: &[Value], carried_to: &str) -> String {
        crate::render(&json!({
            "reason": self.text,
            "carried_to": carried_to,
            "carried_from": self.work_order_id,
            "moved": entries,
            "recorded_at": self.now,
        }))
    }

    fn unmoved(&self, moved: &[Value]) -> Vec<String> {
        self.task_ids
            .iter()
            .filter(|t| !moved.iter().any(|m| m["from_task_id"] == json!(t)))
            .cloned()
            .collect()
    }

    /// `_write`: one side's record. `None` when it landed, else what went wrong.
    fn write(&self, work_order: &str, entries: &[Value], carried_to: &str) -> Option<String> {
        let content = self.record(entries, carried_to);
        let stored = open(self.env)
            .map_err(|e| match &e {
                DoorError::Sqlite(_) => exc_line(&e),
                other => format!("RuntimeError: {other}"),
            })
            .and_then(|conn| {
                artifacts::set_wo_artifact(
                    &conn,
                    work_order,
                    CARRY_KIND,
                    &content,
                    CARRY_KEY,
                    &self.env.now(),
                    None,
                )
                .map_err(|e| exc_line(&DoorError::Authority(e)))
            });
        match stored {
            Ok(true) => None,
            Ok(false) => Some("the write returned False".to_string()),
            Err(cause) => Some(cause),
        }
    }

    /// `_destination_entries`: what the record on `destination` names: what it already did, plus
    /// what moved to it.
    fn destination_entries(&self, destination: &str, moved: &[Value]) -> Vec<Value> {
        let payload = carry_payload(self.env, destination);
        let moved_ids: Vec<&Value> = moved.iter().map(|m| &m["from_task_id"]).collect();
        let mut entries: Vec<Value> = payload
            .get("moved")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
            .filter(|e| {
                e.is_object() && !moved_ids.contains(&e.get("from_task_id").unwrap_or(&Value::Null))
            })
            .cloned()
            .collect();
        entries.extend(
            moved
                .iter()
                .filter(|m| m["carried_to"] == json!(destination))
                .cloned(),
        );
        entries
    }

    /// `_store_record`: write the record for everything moved so far; `None` when it landed on
    /// both sides. BOTH ARE ATTEMPTED, and one failing does not stop the other: which side landed
    /// decides the repair. The task is not deleted from the source until this returns `None`, so a
    /// failed or killed write leaves it open there with its copy on the destination, which
    /// `carry-repair` finds.
    fn store_record(&self, earlier: &[Value], moved: &[Value]) -> Option<Value> {
        let last = moved.last()?;
        let destination = last["carried_to"].as_str().unwrap_or("").to_string();
        let source_cause = self.write(
            self.work_order_id,
            &[earlier, moved].concat(),
            self.new_wo_id,
        );
        let destination_cause = self.write(
            &destination,
            &self.destination_entries(&destination, moved),
            &destination,
        );
        if source_cause.is_none() && destination_cause.is_none() {
            return None;
        }
        let unmoved = self.unmoved(moved);
        Some(json!({
            "ok": false,
            "error": record_failure_advice(
                self.work_order_id,
                &destination,
                last["from_task_id"].as_str().unwrap_or(""),
                source_cause.as_deref(),
                destination_cause.as_deref(),
                &unmoved,
            ),
            "carried_to": destination,
            "moved": moved,
            "unmoved": unmoved,
            "recoverable_by_rerun": source_cause.is_some() && destination_cause.is_some(),
        }))
    }

    fn run(&self) -> Result<Value> {
        let project = self.project_id.clone().unwrap_or_default();
        let mut moved: Vec<Value> = Vec::new();
        let mut adopted: Vec<String> = Vec::new();
        let mut unrecorded: Vec<String> = Vec::new();

        // THE ORIGINAL ACCUMULATES: the artifact is an upsert and the close gate exempts only
        // the tasks it names, so a second carry that wrote only its own tasks would erase the
        // first one's exemption.
        let prior = carry_payload(self.env, self.work_order_id);
        let earlier: Vec<Value> = moved_entries(&prior)
            .into_iter()
            .map(|entry| {
                let mut merged = Map::new();
                merged.insert("carried_to".into(), or_empty(&prior, "carried_to"));
                merged.insert(
                    "reason".into(),
                    prior.get("reason").cloned().unwrap_or(Value::Null),
                );
                for (k, v) in entry {
                    merged.insert(k.clone(), v.clone());
                }
                Value::Object(merged)
            })
            .collect();

        for task_id in self.task_ids {
            let row = self
                .open_tasks
                .iter()
                .find(|o| &o.task_id == task_id)
                .expect("checked above");
            let (copy_id, destination) =
                if let Some((_, copy, holder)) = self.orphans.iter().find(|o| &o.0 == task_id) {
                    adopted.push(task_id.clone());
                    (json!(copy), holder.clone())
                } else {
                    // A raise is a failed move like a refusal.
                    let made = match (self.create_task)(
                        self.env,
                        &NewTask {
                            work_order_id: self.new_wo_id,
                            project_id: &project,
                            title: &row.title,
                            description: row.description.as_deref().unwrap_or(""),
                            acceptance_criteria: row.acceptance_criteria.as_deref(),
                            why: None,
                            carried_from: Some(task_id),
                            actor: None,
                        },
                    ) {
                        Ok(doc) => doc,
                        Err(e) => json!({"ok": false, "error": exc_line(&e)}),
                    };
                    if !is_ok(&made) {
                        let unmoved = self.unmoved(&moved);
                        return Ok(json!({
                            "ok": false,
                            "error": partial_advice(
                                self.work_order_id,
                                self.new_wo_id,
                                task_id,
                                &py_repr(&made),
                                &moved,
                                &unmoved,
                            ),
                            "partial_work_order": self.new_wo_id,
                            "moved": moved,
                            "unmoved": unmoved,
                        }));
                    }
                    (made["task_id"].clone(), self.new_wo_id.to_string())
                };
            moved.push(json!({
                "from_task_id": task_id,
                "to_task_id": copy_id,
                "title": row.title,
                "carried_to": destination,
                "reason": self.text,
            }));
            // RECORDED BEFORE THE TASK LEAVES THE SOURCE, and for each task rather than once after
            // the loop: the record that exempts a task must land first.
            if let Some(failure) = self.store_record(&earlier, &moved) {
                return Ok(failure);
            }
            if !emit_task_deleted(
                self.env,
                task_id,
                self.work_order_id,
                self.project_id,
                self.milestone_id,
                &destination,
            ) {
                unrecorded.push(task_id.clone());
            }
        }

        let mut doc = json!({
            "ok": true,
            "work_order_id": self.work_order_id,
            "carried_to": self.new_wo_id,
            "moved": moved,
            "remaining_tasks": self.total - self.task_ids.len() as i64,
            "next_command": format!("ds work-order close {}", self.work_order_id),
        });
        if !adopted.is_empty() {
            doc["adopted"] = json!(adopted);
        }
        if !unrecorded.is_empty() {
            doc["warnings"] = json!([format!(
                "task.deleted could not be recorded for {} moved task(s) ({}); the carry record \
                 on the work order still exempts them at close, but their rows on the original \
                 will look open until the event is written. Do not re-run the carry: it would \
                 duplicate them.",
                unrecorded.len(),
                unrecorded.join(", ")
            )]);
            doc["unrecorded_deletions"] = json!(unrecorded);
        }
        Ok(doc)
    }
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
