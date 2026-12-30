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

use std::collections::HashMap;
use std::fs::{File, OpenOptions, TryLockError};
use std::path::Path;
use std::time::{Duration, Instant};

use ds_authority::artifacts;
use ds_authority::error::{py_exception_class, py_message};
use ds_authority::pytext;
use rusqlite::OptionalExtension;
use serde_json::{json, Map, Value};

use crate::create::{self, NewTask, NewWorkOrder};
use crate::emit::{self, sdlc_trace};
use crate::{is_ok, open, DoorError, Env, Result};

const CARRY_KIND: &str = "report";
const CARRY_KEY: &str = "carry_over";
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

/// `_recovery_advice`: what the operator can do once the tasks have already moved.
pub fn recovery_advice(
    work_order_id: &str,
    new_wo_id: &str,
    stored_from: bool,
    detail: &str,
    unmoved: &[String],
) -> String {
    let mut head = format!(
        "The tasks were moved to {new_wo_id} but {detail}. The close gate reads the carry-over \
         record to exempt them, so {work_order_id} would refuse to close with the work already \
         gone."
    );
    if !unmoved.is_empty() {
        head.push_str(&format!(
            " The carry stopped there: {} were NOT moved and are still open on {work_order_id}.",
            unmoved.join(", ")
        ));
    }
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
    let already = carried_destinations(env, work_order_id);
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
        return Ok(Err(json!({
            "ok": false,
            "error": format!(
                "Already carried out of this work order: {named}. A task lives on one work \
                 order, so it cannot be carried a second time from here. If the scope changed \
                 again, carry the copy from the work order it went to (`ds work-order tasks \
                 <that work order>`)."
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
    if !is_ok(&created) {
        return Ok(created);
    }
    let new_wo_id = created["work_order_id"].as_str().unwrap_or("").to_string();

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
    total: i64,
    create_task: &'a CreateTask<'a>,
}

impl Carry<'_> {
    /// `_record`: the carry record for the entries given.
    fn record(&self, entries: &[Value]) -> String {
        crate::render(&json!({
            "reason": self.text,
            "carried_to": self.new_wo_id,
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

    /// `_store_record`: write the record for everything moved so far, on both work orders;
    /// `None` when it landed on both. Its failure cannot be silent: the close gate reads it, and
    /// by now the tasks are already moved.
    fn store_record(&self, earlier: &[Value], moved: &[Value]) -> Option<Value> {
        let from_record = self.record(&[earlier, moved].concat());
        let to_record = self.record(moved);
        let stored = (|| -> std::result::Result<(bool, bool), String> {
            let conn = open(self.env).map_err(|e| match &e {
                DoorError::Sqlite(_) => exc_line(&e),
                other => format!("RuntimeError: {other}"),
            })?;
            let stamp = self.env.now();
            let put = |wo: &str, content: &str| {
                artifacts::set_wo_artifact(&conn, wo, CARRY_KIND, content, CARRY_KEY, &stamp, None)
                    .map_err(|e| exc_line(&DoorError::Authority(e)))
            };
            let from = put(self.work_order_id, &from_record)?;
            let to = put(self.new_wo_id, &to_record)?;
            Ok((from, to))
        })();
        let unmoved = self.unmoved(moved);
        let (stored_from, stored_to) = match stored {
            Ok(pair) => pair,
            Err(exc) => {
                return Some(json!({
                    "ok": false,
                    "error": recovery_advice(
                        self.work_order_id,
                        self.new_wo_id,
                        false,
                        &format!("the split could not be recorded ({exc})"),
                        &unmoved,
                    ),
                    "carried_to": self.new_wo_id,
                    "moved": moved,
                    "recoverable_by_rerun": false,
                }));
            }
        };
        if stored_from && stored_to {
            return None;
        }
        let detail = if stored_from {
            "the record did not land on the new work order"
        } else {
            "this authority's schema predates the artifact table"
        };
        Some(json!({
            "ok": false,
            "error": recovery_advice(
                self.work_order_id, self.new_wo_id, stored_from, detail, &unmoved
            ),
            "carried_to": self.new_wo_id,
            "moved": moved,
            "recoverable_by_rerun": false,
        }))
    }

    fn run(&self) -> Result<Value> {
        let project = self.project_id.clone().unwrap_or_default();
        let mut moved: Vec<Value> = Vec::new();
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
            moved.push(json!({
                "from_task_id": task_id,
                "to_task_id": made["task_id"],
                "title": row.title,
                "carried_to": self.new_wo_id,
                "reason": self.text,
            }));
            if !emit_task_deleted(
                self.env,
                task_id,
                self.work_order_id,
                self.project_id,
                self.milestone_id,
                self.new_wo_id,
            ) {
                unrecorded.push(task_id.clone());
            }
            // RECORDED AS IT GOES: the task is gone from the original the moment its
            // `task.deleted` lands, so the record that exempts it lands with it.
            if let Some(failure) = self.store_record(&earlier, &moved) {
                return Ok(failure);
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
