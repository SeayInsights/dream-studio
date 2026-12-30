//! `ds work-order create` and `add-task` (`core/work_orders/mutations.py`: `create_work_order`,
//! `create_task`, `add_task`, `compose_module_boundary`; `interfaces/cli/commands/
//! work_order_query.py`: the two command wrappers).
//!
//! Not ported, refused before anything is written: a work order type that is not one of the ten
//! built-ins (pack manifests are not read, so the declared set is not known) and
//! `add-task --scaffold-test` (it writes a test file).

use std::path::Path;

use ds_authority::pytext;
use rusqlite::{Connection, OpenFlags, OptionalExtension};
use serde_json::{json, Map, Value};

use crate::admission::{self, Context, ExistingCriteria};
use crate::emit::{self, sdlc_trace};
use crate::start::BUILTIN_TYPES;
use crate::{claims, open, roots, DoorError, Env, Result};

pub const PRIORITIES: [&str; 4] = ["blocker", "defect", "normal", "backlog"];
pub const DEFAULT_PRIORITY: &str = "normal";
const MIN_DESCRIPTION_CHARS: usize = 60;

/// `compose_module_boundary`: put the boundary into the description in the form the parser reads.
pub fn compose_module_boundary(description: &str, module_boundary: Option<&str>) -> String {
    let Some(boundary) = module_boundary.filter(|b| !b.is_empty()) else {
        return description.to_string();
    };
    if description.contains("Module boundary:") {
        return description.to_string();
    }
    let usable: Vec<&str> = boundary
        .split(',')
        .map(pytext::strip)
        .filter(|p| admission::is_boundary_path(p))
        .collect();
    if usable.is_empty() {
        return description.to_string();
    }
    let clause = format!("Module boundary: {}.", usable.join(", "));
    let body = description.trim_end_matches(pytext::is_space);
    if body.is_empty() {
        clause
    } else {
        format!("{body}\n\n{clause}")
    }
}

pub struct NewWorkOrder<'a> {
    pub project_id: &'a str,
    pub milestone_id: Option<&'a str>,
    pub title: &'a str,
    pub description: &'a str,
    pub work_order_type: Option<&'a str>,
    pub priority: &'a str,
    pub originating_symptom: Option<&'a str>,
    pub module_boundary: Option<&'a str>,
    pub actor: Option<&'a str>,
}

fn emit_and_project(env: &Env, event_type: &str, payload: Value, trace: Value, now: &str) {
    // Python swallows every failure of the write and of the tick: the row is then simply not
    // there yet, and the result still says ok.
    let doc = emit::envelope(env, event_type, payload, "info", trace, now);
    let _ = emit::spool_event(env, &doc);
    emit::sync_tick(env);
}

/// A work order type that is not a built-in one is left to Python, which reads the pack manifests
/// to say whether a pack declares it. Nothing has been written when this answers.
pub fn left_to_python_unless_builtin(work_order_type: Option<&str>) -> Result<()> {
    if let Some(ty) = work_order_type.filter(|t| !t.is_empty()) {
        if !BUILTIN_TYPES.contains(&ty) {
            return Err(DoorError::Refused(format!(
                "work order type {ty:?} is not one of the built-in types; pack manifests are \
                 not read, so whether a pack declares it is not known here (run the Python \
                 `ds`)"
            )));
        }
    }
    Ok(())
}

/// `create_work_order`: emit `work_order.created`, project it, report.
pub fn create_work_order(env: &Env, w: &NewWorkOrder<'_>) -> Result<Value> {
    let Some(milestone_id) = w.milestone_id else {
        return Ok(json!({"ok": false, "error":
            "milestone_id is required: every work order must belong to a milestone"}));
    };
    if !PRIORITIES.contains(&w.priority) {
        return Ok(json!({"ok": false, "error": format!(
            "priority {} is not one the platform declares. Valid: {}. The queue sorts on this, \
             so an unrecognised value is not a label that reads oddly -- it decides when the \
             work is picked up.",
            pytext::repr_str(w.priority), PRIORITIES.join(", "))}));
    }
    left_to_python_unless_builtin(w.work_order_type)?;
    let described = pytext::strip(w.description).chars().count();
    if described < MIN_DESCRIPTION_CHARS {
        return Ok(json!({"ok": false, "error": format!(
            "description is required: a work order is the prompt for the tasks under it, so it \
             must say what is being done and why (at least {MIN_DESCRIPTION_CHARS} characters; \
             got {described}). The module boundary is composed in separately and does not count.")}));
    }

    let conn = open(env)?;
    let work_order_id = env.new_id();
    let now = env.now();
    let project: Option<String> = conn
        .query_row(
            "SELECT project_id FROM business_projects WHERE project_id = ?",
            [w.project_id],
            |r| r.get(0),
        )
        .optional()?;
    if project.is_none() {
        return Ok(json!({"ok": false, "error": format!("Project not found: {}", w.project_id)}));
    }
    let milestone: Option<String> = conn
        .query_row(
            "SELECT milestone_id FROM business_milestones WHERE milestone_id = ?",
            [milestone_id],
            |r| r.get(0),
        )
        .optional()?;
    if milestone.is_none() {
        return Ok(json!({"ok": false, "error": format!("Milestone not found: {milestone_id}")}));
    }
    drop(conn);

    let mut payload = Map::new();
    payload.insert("title".into(), json!(w.title));
    payload.insert("status".into(), json!("created"));
    payload.insert("type".into(), json!(w.work_order_type.unwrap_or("")));
    payload.insert("priority".into(), json!(w.priority));
    if let Some(symptom) = w.originating_symptom {
        payload.insert("originating_symptom".into(), json!(symptom));
    }
    payload.insert(
        "description".into(),
        json!(compose_module_boundary(w.description, w.module_boundary)),
    );
    let trace = sdlc_trace(
        &[
            ("project_id", json!(w.project_id)),
            ("milestone_id", json!(milestone_id)),
            ("work_order_id", json!(work_order_id)),
        ],
        w.actor,
    );
    emit_and_project(
        env,
        "work_order.created",
        Value::Object(payload),
        trace,
        &now,
    );

    let mut out = Map::new();
    out.insert("ok".into(), json!(true));
    out.insert("work_order_id".into(), json!(work_order_id));
    out.insert("project_id".into(), json!(w.project_id));
    out.insert("milestone_id".into(), json!(milestone_id));
    out.insert("title".into(), json!(w.title));
    out.insert("status".into(), json!("created"));
    if let Some(note) = claims::note(w.description) {
        out.insert("unverified_claims".into(), json!(note));
    }
    Ok(Value::Object(out))
}

/// What `ds work-order create` prints, as the printed blocks in order: JSON documents as values,
/// text as strings (a block may span lines). The exit code is 1 when the result is not ok.
pub fn create_command(env: &Env, w: &NewWorkOrder<'_>) -> Result<(Vec<Value>, i32)> {
    let result = create_work_order(env, w)?;
    if !crate::is_ok(&result) {
        return Ok((vec![result], 1));
    }
    let id = result["work_order_id"].as_str().unwrap_or("").to_string();
    let mut docs = vec![result.clone()];
    if let Some(claim) = result.get("unverified_claims").and_then(Value::as_str) {
        docs.push(json!(format!("\nUNVERIFIED CLAIM: {claim}")));
    }
    let short: String = id.chars().take(8).collect();
    docs.push(json!(format!(
        "\nWork order created: {short}\nA work order carries MORE THAN ONE task. Add them \
         with:\n  ds work-order add-task {id} --title ... --acceptance TEST-CHECK:..."
    )));
    Ok((docs, 0))
}

/// Where a task's TEST-CHECK file is looked for: the work order's own project root, else the
/// directory the command was run from.
fn admission_root(env: &Env, work_order_id: &str) -> Option<std::path::PathBuf> {
    roots::resolve_project_root(&env.db, work_order_id).or_else(|| env.cwd.clone())
}

pub struct NewTask<'a> {
    pub work_order_id: &'a str,
    pub project_id: &'a str,
    pub title: &'a str,
    pub description: &'a str,
    pub acceptance_criteria: Option<&'a str>,
    pub why: Option<&'a str>,
    /// The task this one is a move of: the one case the criterion floor does not apply to.
    pub carried_from: Option<&'a str>,
    pub actor: Option<&'a str>,
}

/// `create_task`: the criterion floor, then `task.created` and the projection.
pub fn create_task(env: &Env, t: &NewTask<'_>) -> Result<Value> {
    let mut description = t.description.to_string();
    if t.carried_from.is_none() {
        let root = admission_root(env, t.work_order_id);
        if let Some(refusal) = admission::criterion_refusal(
            t.acceptance_criteria,
            t.why,
            Some(t.description),
            root.as_deref(),
        ) {
            return Ok(json!({
                "ok": false,
                "error": "a task nobody can check cannot be filed",
                "refusals": [refusal],
                "remedy": "pass acceptance_criteria with a TEST-CHECK / SQL-CHECK naming \
                           something that exists, or why='<20+ characters saying why this claim \
                           cannot be computed>'",
            }));
        }
        let no_criteria = t.acceptance_criteria.is_none_or(str::is_empty);
        if no_criteria && t.why.is_some_and(|w| !w.is_empty()) {
            description = admission::compose_declared_reason(Some(t.description), t.why);
        }
    }

    let conn = open(env)?;
    let task_id = env.new_id();
    let now = env.now();
    let milestone_id: Option<String> = conn
        .query_row(
            "SELECT work_order_id, milestone_id FROM business_work_orders WHERE work_order_id = ?",
            [t.work_order_id],
            |r| r.get(1),
        )
        .optional()?
        .flatten();
    drop(conn);

    let trace = sdlc_trace(
        &[
            ("project_id", json!(t.project_id)),
            (
                "milestone_id",
                milestone_id.as_ref().map_or(Value::Null, |m| json!(m)),
            ),
            ("work_order_id", json!(t.work_order_id)),
            ("task_id", json!(task_id)),
        ],
        t.actor,
    );
    emit_and_project(
        env,
        "task.created",
        json!({
            "title": t.title,
            "description": description,
            "acceptance_criteria": t.acceptance_criteria,
            "status": "created",
        }),
        trace,
        &now,
    );

    let mut out = Map::new();
    out.insert("ok".into(), json!(true));
    out.insert("task_id".into(), json!(task_id));
    out.insert("work_order_id".into(), json!(t.work_order_id));
    out.insert("title".into(), json!(t.title));
    out.insert("status".into(), json!("pending"));
    if let Some(note) = claims::note(&description) {
        out.insert("unverified_claims".into(), json!(note));
    }
    if let Some(c) = t.acceptance_criteria {
        out.insert("acceptance_criteria".into(), json!(c));
    }
    Ok(Value::Object(out))
}

pub struct AddTask<'a> {
    pub work_order_id: &'a str,
    pub title: &'a str,
    pub description: &'a str,
    pub acceptance_criteria: Option<&'a str>,
    pub why: Option<&'a str>,
    pub project_id: Option<&'a str>,
    /// Where a path named in the title or description is looked for (Python's `source_root`).
    pub source_root: &'a Path,
    pub actor: Option<&'a str>,
}

struct WoContext {
    description: String,
    titles: Vec<String>,
    criteria: ExistingCriteria,
}

/// The work order's description and its tasks, from a read-only connection. Empty when any of
/// it cannot be read: admission degrades to the checks that need no context.
fn read_context(env: &Env, work_order_id: &str) -> WoContext {
    let read = || -> rusqlite::Result<WoContext> {
        let conn = Connection::open_with_flags(
            &env.db,
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_URI,
        )?;
        let description: Option<Option<String>> = conn
            .query_row(
                "SELECT description FROM business_work_orders WHERE work_order_id = ?",
                [work_order_id],
                |r| r.get(0),
            )
            .optional()?;
        let mut stmt = conn.prepare(
            "SELECT title, acceptance_criteria, status FROM business_tasks WHERE work_order_id = ?",
        )?;
        let rows: Vec<(Option<String>, Option<String>, Option<String>)> = stmt
            .query_map([work_order_id], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?
            .collect::<rusqlite::Result<_>>()?;
        let mut criteria: ExistingCriteria = Vec::new();
        for (title, ac, status) in &rows {
            let open = matches!(status.as_deref(), Some("pending" | "in_progress"));
            let key = pytext::strip(ac.as_deref().unwrap_or("")).to_string();
            if open && !key.is_empty() {
                let title = title.clone().unwrap_or_default();
                match criteria.iter_mut().find(|(k, _)| *k == key) {
                    Some(slot) => slot.1 = title,
                    None => criteria.push((key, title)),
                }
            }
        }
        Ok(WoContext {
            description: description.flatten().unwrap_or_default(),
            titles: rows
                .iter()
                .map(|r| r.0.clone().unwrap_or_default())
                .collect(),
            criteria,
        })
    };
    read().unwrap_or(WoContext {
        description: String::new(),
        titles: Vec::new(),
        criteria: Vec::new(),
    })
}

const REMEDY: &str = "pass acceptance_criteria with a TEST-CHECK / SQL-CHECK naming something \
                      that exists, or why='<20+ characters saying why this claim cannot be \
                      computed>'";

/// `add_task`: the full admission (criterion, boundary, duplicate), then `create_task`.
pub fn add_task(env: &Env, a: &AddTask<'_>) -> Result<Value> {
    let ctx = read_context(env, a.work_order_id);
    let root = admission_root(env, a.work_order_id);
    let target_paths =
        admission::paths_named(&format!("{} {}", a.title, a.description), a.source_root);
    let verdict = admission::admit_task(
        a.title,
        a.acceptance_criteria,
        a.why,
        &Context {
            work_order_description: &ctx.description,
            existing_titles: &ctx.titles,
            existing_criteria: &ctx.criteria,
            target_paths: &target_paths,
            project_root: root.as_deref(),
        },
    );
    if verdict["admitted"] != json!(true) {
        return Ok(json!({
            "ok": false,
            "error": "admission refused to file this task",
            "refusals": verdict["refusals"],
            "unknowns": verdict["unknowns"],
            "remedy": REMEDY,
        }));
    }

    let project_id = match a.project_id {
        Some(p) => p.to_string(),
        None => {
            let found: Option<String> = Connection::open_with_flags(
                &env.db,
                OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_URI,
            )
            .ok()
            .and_then(|c| {
                c.query_row(
                    "SELECT project_id FROM business_work_orders WHERE work_order_id = ?",
                    [a.work_order_id],
                    |r| r.get::<_, Option<String>>(0),
                )
                .optional()
                .ok()
            })
            .flatten()
            .flatten();
            match found {
                Some(p) => p,
                None => {
                    return Ok(json!({"ok": false, "error": format!(
                        "Work order {} is not projected yet, so its project could not be read. \
                         Pass project_id explicitly.", a.work_order_id)}));
                }
            }
        }
    };
    let mut result = create_task(
        env,
        &NewTask {
            work_order_id: a.work_order_id,
            project_id: &project_id,
            title: a.title,
            description: a.description,
            acceptance_criteria: a.acceptance_criteria,
            why: a.why,
            carried_from: None,
            actor: a.actor,
        },
    )?;
    if crate::is_ok(&result)
        && verdict["unknowns"]
            .as_array()
            .is_some_and(|u| !u.is_empty())
    {
        result["unknowns"] = verdict["unknowns"].clone();
    }
    Ok(result)
}

/// What `ds work-order add-task` prints, in order: text blocks as strings, JSON as values.
pub fn add_task_command(env: &Env, a: &AddTask<'_>) -> Result<(Vec<Value>, i32)> {
    let mut result = add_task(env, a)?;
    if !crate::is_ok(&result) && result.get("refusals").is_some() {
        result["remedy"] = json!(
            "add --acceptance with a TEST-CHECK / SQL-CHECK, --scaffold-test PATH to file \
             test-first against a failing stub (code that does not exist yet), or --why \
             '<20+ characters saying why this claim cannot be computed>'"
        );
        return Ok((vec![result], 1));
    }
    if !crate::is_ok(&result)
        && result["error"]
            .as_str()
            .is_some_and(|e| e.contains("not projected yet"))
    {
        result["error"] = json!(format!(
            "Work order {} is not projected yet, so its project could not be read. Pass \
             --project <project_id>.",
            a.work_order_id
        ));
        return Ok((vec![result], 1));
    }
    if !crate::is_ok(&result) {
        return Ok((vec![result], 1));
    }
    let mut docs = Vec::new();
    let unknowns = result
        .as_object_mut()
        .and_then(|m| m.shift_remove("unknowns"))
        .and_then(|u| u.as_array().cloned())
        .unwrap_or_default();
    for unknown in &unknowns {
        if unknown["observed"] == json!(true) {
            docs.push(json!(format!(
                "NOTED ({}): {}",
                unknown["check"].as_str().unwrap_or(""),
                unknown["reason"].as_str().unwrap_or("")
            )));
        }
    }
    let claim = result
        .get("unverified_claims")
        .and_then(Value::as_str)
        .map(str::to_string);
    docs.push(result);
    if let Some(claim) = claim {
        docs.push(json!(format!("\nUNVERIFIED CLAIM: {claim}")));
    }
    if a.acceptance_criteria.is_none_or(str::is_empty) {
        docs.push(json!(format!(
            "\nFiled with no executable criterion, on a declared reason. Close cannot verify \
             this task by computation, so it rests on someone reading it:\n  {}",
            admission::squash(a.why.unwrap_or(""))
        )));
    }
    Ok((docs, 0))
}
