//! `ds work-order start` (`interfaces/cli/commands/work_order_lifecycle._work_order_start`,
//! `core/work_orders/start_{brief,main,context,shared}.py`).
//!
//! Not ported, and refused before anything is written: `--checkout` (and the implicit
//! binding Python makes when it is run from a linked worktree of the registered repository),
//! a design brief with a design system (its reference directory comes from the installed
//! catalog), a work order type that is not one of the ten built-ins (pack manifests are not
//! read), and the interactive y/N prompt for a UI work order with no locked brief.

use std::io::IsTerminal;
use std::path::Path;

use ds_authority::artifacts;
use ds_authority::close_gates::{check_structure, render_structure_warning};
use ds_authority::lifecycle::transition_refusal;
use ds_authority::pytext;
use regex::Regex;
use rusqlite::{Connection, OptionalExtension};
use serde_json::{json, Map, Value};

use crate::emit::{self, authored_trace};
use crate::roots::{self, py_path_str};
use crate::{boundary, open, DoorError, Env, Result};

const TERMINAL: &[&str] = &["closed", "cancelled", "deleted"];
pub const BUILTIN_TYPES: &[&str] = &[
    "api_endpoint",
    "authentication",
    "data_pipeline",
    "deployment",
    "documentation",
    "game_mechanic",
    "infrastructure",
    "saas_feature",
    "ui_component",
    "ui_page",
];
const UI_BEARING: &[&str] = &["ui_component", "ui_page"];

pub struct Options<'a> {
    pub source_root: &'a Path,
    /// The directory the command was run from (Python's `Path.cwd()`).
    pub cwd: &'a Path,
    pub in_sequence: bool,
    pub accept_structure: Option<&'a str>,
    pub checkout: Option<&'a Path>,
    pub actor: Option<&'a str>,
}

/// What the command prints to standard error, in order.
#[derive(Default)]
pub struct Notes {
    pub stderr: Vec<String>,
}

struct Brief {
    work_order_id: String,
    title: Option<String>,
    description: Option<String>,
    status: Option<String>,
    type_id: String,
    label: Option<String>,
    pre_gate: Option<String>,
    build_exec: Option<String>,
    post_gate: Option<String>,
    milestone_id: Option<String>,
    milestone_title: Option<String>,
    milestone_description: Option<String>,
    project_id: Option<String>,
    project_name: Option<String>,
    project_description: Option<String>,
    module_boundary: Vec<String>,
    marker_project_id: Option<String>,
    pending_tasks: Vec<(Option<String>, Option<String>)>,
    brief_warning: bool,
    gotchas: Vec<(Option<String>, Option<String>, Option<String>)>,
    blocking_dependency_count: i64,
    blocking_milestone_count: i64,
}

fn opt(v: &Option<String>) -> Value {
    v.as_ref().map(|s| json!(s)).unwrap_or(Value::Null)
}

fn boundary_globs(description: &str) -> Vec<String> {
    let re = Regex::new(r"Module boundary:\s*([^.\n]+(?:\.[a-z]+[^.\n]*)*)").expect("static regex");
    let bare = Regex::new(r"^[a-zA-Z0-9_-]+$").expect("static regex");
    let Some(caps) = re.captures(description) else {
        return Vec::new();
    };
    caps[1]
        .split(',')
        .map(|p| pytext::strip(p).trim_end_matches('.').to_string())
        .map(|p| pytext::strip(&p).to_string())
        .filter(|p| !p.is_empty() && (p.contains('/') || p.contains('.') || bare.is_match(p)))
        .collect()
}

/// `emitters.claude_code.project.read_project_id`.
fn read_project_id(root: &Path) -> Option<String> {
    let raw = std::fs::read(root.join(".dream-studio-project")).ok()?;
    let raw = String::from_utf8(raw).ok()?;
    let raw = pytext::strip(&raw).to_string();
    let uuid = Regex::new(r"(?i)^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
        .expect("static regex");
    if let Ok(Value::Object(m)) = serde_json::from_str::<Value>(&raw) {
        if let Some(v) = m.get("project_id") {
            let text = match v {
                Value::String(s) => s.clone(),
                other => other.to_string(),
            };
            let text = pytext::strip(&text).to_string();
            return uuid.is_match(&text).then_some(text);
        }
    }
    let first = pytext::splitlines(&raw)
        .first()
        .map(|l| pytext::strip(l).to_string())
        .unwrap_or_default();
    uuid.is_match(&first).then_some(first)
}

/// `read_work_order_brief`. `Err(doc)` is the `{"ok": false, ...}` Python returns.
fn read_brief(
    conn: &Connection,
    source_root: &Path,
    work_order_id: &str,
) -> Result<std::result::Result<Brief, Value>> {
    type Row = (
        String,
        Option<String>,
        Option<String>,
        Option<String>,
        Option<String>,
        Option<String>,
        Option<String>,
    );
    let wo: Option<Row> = conn
        .query_row(
            "SELECT work_order_id, title, status, work_order_type, milestone_id, project_id, \
             description FROM business_work_orders WHERE work_order_id = ?",
            [work_order_id],
            |r| {
                Ok((
                    r.get(0)?,
                    r.get(1)?,
                    r.get(2)?,
                    r.get(3)?,
                    r.get(4)?,
                    r.get(5)?,
                    r.get(6)?,
                ))
            },
        )
        .optional()?;
    let Some((wo_id, title, status, wo_type, milestone_id, project_id, description)) = wo else {
        return Ok(Err(
            json!({"ok": false, "error": format!("Work order not found: {work_order_id}")}),
        ));
    };
    let module_boundary = boundary_globs(description.as_deref().unwrap_or(""));
    let Some(wo_type) = wo_type.filter(|t| !t.is_empty()) else {
        return Ok(Err(
            json!({"ok": false, "error": "Work order has no type assigned"}),
        ));
    };
    type TypeRow = (
        String,
        Option<String>,
        Option<String>,
        Option<String>,
        Option<String>,
    );
    let type_row: Option<TypeRow> = conn
        .query_row(
            "SELECT type_id, label, pre_build_gate, build_executor, post_build_gate, \
             workflow_template, precondition_skill FROM business_work_order_types \
             WHERE type_id = ?",
            [&wo_type],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
        )
        .optional()?;
    if !BUILTIN_TYPES.contains(&wo_type.as_str()) {
        return Err(DoorError::Refused(format!(
            "work order type {wo_type:?} is not one of the built-in types; pack manifests are \
             not read by this port"
        )));
    }
    let Some((type_id, label, pre_gate, build_exec, post_gate)) = type_row else {
        return Err(DoorError::Refused(format!(
            "work order type {wo_type:?} has no business_work_order_types row; deriving a \
             profile from the registry is not ported"
        )));
    };

    let (mut milestone_title, mut milestone_description) = (None, None);
    if let Some(mid) = milestone_id.as_deref().filter(|m| !m.is_empty()) {
        if let Some((t, d)) = conn
            .query_row(
                "SELECT title, description FROM business_milestones WHERE milestone_id = ?",
                [mid],
                |r| {
                    Ok((
                        r.get::<_, Option<String>>(0)?,
                        r.get::<_, Option<String>>(1)?,
                    ))
                },
            )
            .optional()?
        {
            milestone_title = t;
            milestone_description = d;
        }
    }
    let proj: Option<(Option<String>, Option<String>)> = conn
        .query_row(
            "SELECT name, description FROM business_projects WHERE project_id = ?",
            [&project_id],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    let (project_name, project_description) = match proj {
        Some((n, d)) => (n, d),
        None => (project_id.clone(), None),
    };

    let mut stmt = conn.prepare(
        "SELECT title, acceptance_criteria FROM business_tasks \
         WHERE work_order_id = ? AND status = 'pending' ORDER BY created_at ASC",
    )?;
    let pending_tasks: Vec<(Option<String>, Option<String>)> = stmt
        .query_map([work_order_id], |r| Ok((r.get(0)?, r.get(1)?)))?
        .collect::<std::result::Result<_, _>>()?;

    let mut brief_warning = false;
    if UI_BEARING.contains(&type_id.as_str())
        && project_id.as_deref().is_some_and(|p| !p.is_empty())
    {
        let b: std::result::Result<Option<(Option<String>, Option<String>)>, _> = conn
            .query_row(
                "SELECT status, design_system FROM business_design_briefs \
                 WHERE project_id = ? ORDER BY created_at DESC LIMIT 1",
                [&project_id],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional();
        match b {
            Ok(Some((Some(s), ds))) if s == "locked" => {
                if ds.as_deref().is_some_and(|d| !d.is_empty()) {
                    return Err(DoorError::Refused(
                        "a locked design brief with a design system adds a catalog reference \
                         to the context; the catalog is not read by this port"
                            .into(),
                    ));
                }
                return Err(DoorError::Refused(
                    "a locked design brief is rendered into the context; not ported".into(),
                ));
            }
            Ok(_) => brief_warning = true,
            Err(_) => brief_warning = true,
        }
    }

    let marker_project_id = read_project_id(source_root);

    let like = if type_id.is_empty() {
        String::new()
    } else {
        format!("{type_id}%")
    };
    let gotchas: Vec<(Option<String>, Option<String>, Option<String>)> = (|| {
        let mut stmt = conn
            .prepare(
                "SELECT severity, title, fix FROM reg_gotchas WHERE skill_id = ? OR skill_id \
                 LIKE ? ORDER BY times_hit DESC, discovered DESC LIMIT 3",
            )
            .ok()?;
        let rows = stmt
            .query_map(
                rusqlite::params![build_exec.clone().unwrap_or_default(), like],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .ok()?;
        rows.collect::<std::result::Result<Vec<_>, _>>().ok()
    })()
    .unwrap_or_default();

    let blocking_dependency_count: i64 = conn.query_row(
        "SELECT COUNT(*) FROM work_order_dependencies dep \
         INNER JOIN business_work_orders dep_wo ON dep.depends_on_id = dep_wo.work_order_id \
         WHERE dep.work_order_id = ? AND dep_wo.status != 'closed'",
        [&wo_id],
        |r| r.get(0),
    )?;
    let mut blocking_milestone_count = 0i64;
    if let Some(mid) = milestone_id.as_deref().filter(|m| !m.is_empty()) {
        let order: Option<Option<i64>> = conn
            .query_row(
                "SELECT order_index FROM business_milestones WHERE milestone_id = ?",
                [mid],
                |r| r.get(0),
            )
            .optional()?;
        if let Some(order) = order {
            blocking_milestone_count = conn.query_row(
                "SELECT COUNT(*) FROM business_work_orders wo \
                 LEFT JOIN business_milestones m ON wo.milestone_id = m.milestone_id \
                 WHERE wo.project_id = ? AND m.order_index < ? AND wo.status NOT IN (?,?,?)",
                rusqlite::params![project_id, order, TERMINAL[0], TERMINAL[1], TERMINAL[2]],
                |r| r.get(0),
            )?;
        }
    }

    Ok(Ok(Brief {
        work_order_id: wo_id,
        title,
        description,
        status,
        type_id,
        label,
        pre_gate,
        build_exec,
        post_gate,
        milestone_id,
        milestone_title,
        milestone_description,
        project_id,
        project_name,
        project_description,
        module_boundary,
        marker_project_id,
        pending_tasks,
        brief_warning,
        gotchas,
        blocking_dependency_count,
        blocking_milestone_count,
    }))
}

fn nonblank(v: &Option<String>) -> Option<&str> {
    v.as_deref().filter(|t| !pytext::strip(t).is_empty())
}

/// `write_work_order_context`'s rendered text.
fn render_context(b: &Brief, now: &str) -> String {
    let dash = "\u{2014}";
    let mut lines: Vec<String> = vec![
        format!(
            "# Work Order: {}",
            b.title.clone().unwrap_or_else(|| "None".into())
        ),
        String::new(),
        format!("**ID:** `{}`", b.work_order_id),
        format!(
            "**Type:** {} (`{}`)",
            b.label.clone().unwrap_or_else(|| "None".into()),
            b.type_id
        ),
        format!(
            "**Status:** {}",
            b.status.clone().unwrap_or_else(|| "None".into())
        ),
        format!(
            "**Project:** {} (`{}`)",
            b.project_name.clone().unwrap_or_else(|| "None".into()),
            b.project_id.clone().unwrap_or_else(|| "None".into())
        ),
    ];
    if let Some(t) = b.milestone_title.as_deref().filter(|t| !t.is_empty()) {
        lines.push(format!("**Milestone:** {t}"));
    }
    if let Some(m) = b.marker_project_id.as_deref().filter(|t| !t.is_empty()) {
        lines.push(format!("**Active project (marker):** `{m}`"));
    }
    let chain = [
        ("Why this project exists", &b.project_description),
        ("What this milestone delivers", &b.milestone_description),
        ("What this work order is for", &b.description),
    ];
    if chain.iter().any(|(_, t)| nonblank(t).is_some()) {
        lines.extend(["".into(), "## The prompt chain".into(), "".into()]);
        for (label, text) in chain {
            if let Some(t) = nonblank(text) {
                lines.extend([
                    format!("**{label}**"),
                    String::new(),
                    pytext::strip(t).to_string(),
                    String::new(),
                ]);
            }
        }
    }
    let or_dash = |v: &Option<String>| {
        v.clone()
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| dash.into())
    };
    lines.extend([
        String::new(),
        "## Gates".into(),
        String::new(),
        format!("- **Pre-build gate:** {}", or_dash(&b.pre_gate)),
        format!("- **Build executor:** {}", or_dash(&b.build_exec)),
        format!("- **Post-build gate:** {}", or_dash(&b.post_gate)),
        String::new(),
        "## Open Tasks".into(),
        String::new(),
    ]);
    if b.pending_tasks.is_empty() {
        lines.push("_No pending tasks._".into());
    } else {
        for (title, criterion) in &b.pending_tasks {
            lines.push(format!(
                "- [ ] {}",
                title.clone().unwrap_or_else(|| "None".into())
            ));
            let c = pytext::strip(criterion.as_deref().unwrap_or(""));
            if !c.is_empty() {
                for l in pytext::splitlines(c) {
                    if !pytext::strip(l).is_empty() {
                        lines.push(format!("      {}", pytext::strip(l)));
                    }
                }
            }
        }
    }
    if b.brief_warning {
        lines.extend([
            String::new(),
            "> **WARNING:** No locked design brief found. Run `website:discover` before \
             building UI for consistent results."
                .into(),
        ]);
    }
    let boundary_text = if b.module_boundary.is_empty() {
        "none".to_string()
    } else {
        b.module_boundary.join(", ")
    };
    lines.extend([
        String::new(),
        "## DREAM STUDIO WORK ORDER".into(),
        String::new(),
        "Source edits are observed by the hook; task and close gates use the authority.".into(),
        String::new(),
        format!("Declared module boundary: {boundary_text}"),
        format!("ACTIVE work order: {}", b.work_order_id),
        "Open tasks: listed above under ## Open Tasks; read live status with `ds work-order tasks`."
            .into(),
        String::new(),
        "WORKFLOW:".into(),
        "1. Keep edits within the declared module boundary and record newly found defects".into(),
        "   as work orders in the authority.".into(),
        "2. Complete tasks in the order listed unless tasks are clearly independent".into(),
        "   of each other; independent tasks may be executed in parallel waves, but".into(),
        "   each task must still be marked done individually with `ds work-order task-done`".into(),
        "   as it completes.".into(),
        "3. Hand completed work to `ds work-order review`; close through the review and".into(),
        "   delivery gates with `ds work-order close` when they pass.".into(),
        "4. If you encounter an out-of-scope defect, register it as a NEW authority".into(),
        "   work order (status 'created', backlog sequence) before continuing, and".into(),
        "   put the GitHub issue number in the WO description if you file one.".into(),
        format!("   A note alone or a GitHub issue alone is NOT sufficient tracking {dash}"),
        "   anything outside the authority is invisible to Dream Studio routing.".into(),
        "   Do not fix it inline.".into(),
        "5. Mirror the task list above into your native todo display and keep it in".into(),
        "   sync with SQLite as tasks complete. SQLite is the authority; the todo".into(),
        "   display is a mirror.".into(),
        String::new(),
        "A module boundary guides attribution; source-edit observation does not deny an edit."
            .into(),
    ]);
    if !b.gotchas.is_empty() {
        lines.extend([
            String::new(),
            "## Known Issues (from past sessions)".into(),
            String::new(),
        ]);
        for (sev, title, fix) in &b.gotchas {
            lines.push(format!(
                "- **[{}]** {}",
                sev.clone().unwrap_or_else(|| "None".into()),
                title.clone().unwrap_or_else(|| "None".into())
            ));
            if let Some(f) = fix.as_deref().filter(|f| !f.is_empty()) {
                lines.push(format!("  Fix: {f}"));
            }
        }
    }
    lines.extend([String::new(), format!("_Generated: {now}_"), String::new()]);
    lines.join("\n")
}

/// `_check_sequence_order`: earlier work orders of the same milestone that are not finished.
fn sequence_blockers(conn: &Connection, work_order_id: &str) -> Vec<Value> {
    let run = || -> rusqlite::Result<Vec<Value>> {
        let row: Option<(Option<String>, Option<i64>)> = conn
            .query_row(
                "SELECT milestone_id, sequence_order FROM business_work_orders \
                 WHERE work_order_id = ?",
                [work_order_id],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()?;
        let Some((Some(milestone), Some(seq))) = row else {
            return Ok(Vec::new());
        };
        let mut stmt = conn.prepare(
            "SELECT work_order_id, title, sequence_order FROM business_work_orders \
             WHERE milestone_id = ? AND work_order_id != ? AND sequence_order < ? \
             AND status NOT IN (?,?,?) ORDER BY sequence_order ASC",
        )?;
        let rows = stmt.query_map(
            rusqlite::params![
                milestone,
                work_order_id,
                seq,
                TERMINAL[0],
                TERMINAL[1],
                TERMINAL[2]
            ],
            |r| {
                Ok(json!({
                    "work_order_id": r.get::<_, Option<String>>(0)?,
                    "title": r.get::<_, Option<String>>(1)?,
                    "sequence_order": r.get::<_, Option<i64>>(2)?,
                }))
            },
        )?;
        rows.collect()
    };
    run().unwrap_or_default()
}

fn blockers_line(blockers: &[Value]) -> String {
    blockers
        .iter()
        .map(|b| {
            format!(
                "{} (seq={}, id={})",
                py_str(&b["title"]),
                py_str(&b["sequence_order"]),
                py_str(&b["work_order_id"])
            )
        })
        .collect::<Vec<_>>()
        .join("; ")
}

fn py_str(v: &Value) -> String {
    match v {
        Value::Null => "None".into(),
        Value::String(s) => s.clone(),
        other => other.to_string(),
    }
}

/// `ds work-order start WORK_ORDER_ID`: the document it prints, and what it says on stderr.
pub fn start_work_order(
    env: &Env,
    work_order_id: &str,
    opts: &Options<'_>,
) -> Result<(Value, Notes)> {
    let mut notes = Notes::default();
    crate::refuse_inside_a_launched_run("work-order start")?;
    if opts.checkout.is_some() {
        return Err(DoorError::Refused(
            "`--checkout` binds the work order to a checkout and records the binding; not \
             ported (run the Python `ds`)"
                .into(),
        ));
    }
    let conn = open(env)?;
    let brief = match read_brief(&conn, opts.source_root, work_order_id)? {
        Ok(b) => b,
        Err(doc) => return Ok((doc, notes)),
    };

    // The CLI warns and, with no terminal to ask, goes ahead.
    if brief.brief_warning {
        notes.stderr.push(
            "WARNING: No locked design brief found. It is strongly recommended to run \
             website:discover before building UI. Continue anyway? [y/N]"
                .into(),
        );
        if std::io::stdin().is_terminal() {
            return Err(DoorError::Refused(
                "the interactive y/N confirmation for a UI work order with no locked brief is \
                 not ported; run it with input redirected, or use the Python `ds`"
                    .into(),
            ));
        }
    }

    // Run from a linked worktree of the registered repository, Python binds the work order
    // to that checkout. That is the bound start, which is not ported.
    let current = brief.status.clone();
    if current.as_deref() == Some("created") {
        let declared = roots::resolve(&env.db, work_order_id).declared;
        if let Some(declared) = declared {
            match roots::validate_checkout(&declared, opts.cwd) {
                Ok(top) => {
                    if top != roots::resolve_path(&declared) {
                        return Err(DoorError::Refused(format!(
                            "the current directory is another checkout of the registered \
                             repository ({}); Python would bind the work order to it, and \
                             binding is not ported",
                            py_path_str(&top)
                        )));
                    }
                }
                Err(Ok(_value_error)) => {}
                Err(Err(runtime)) => {
                    return Ok((json!({"ok": false, "error": runtime}), notes));
                }
            }
        }
    }

    // ---- start_work_order ----
    if current.as_deref() != Some("in_progress") {
        if let Some(refusal) = transition_refusal(work_order_id, current.as_deref(), "in_progress")
        {
            return Ok((
                json!({"ok": false, "error": refusal, "status": opt(&current)}),
                notes,
            ));
        }
    }
    if brief.blocking_dependency_count > 0 {
        return Ok((
            json!({"ok": false, "error": format!(
                "Cannot start this work order \u{2014} {} declared dependenc(y/ies) are not \
                 closed yet. See 'ds work-order list' for their status, or 'ds work-order \
                 remove-dep' if the dependency no longer holds.",
                brief.blocking_dependency_count)}),
            notes,
        ));
    }
    let out_of_order = brief.blocking_milestone_count;
    let existing_boundary = if current.as_deref() == Some("in_progress") {
        boundary::read(&conn, work_order_id)
    } else {
        None
    };
    let seq_blockers = sequence_blockers(&conn, work_order_id);
    if !seq_blockers.is_empty() && opts.in_sequence {
        return Ok((
            json!({
                "ok": false,
                "error": format!(
                    "Out-of-sequence start blocked \u{2014} {} earlier WO(s) in this milestone \
                     are not closed: {}",
                    seq_blockers.len(),
                    blockers_line(&seq_blockers)),
                "sequence_blockers": seq_blockers,
            }),
            notes,
        ));
    }

    let structure = check_structure(&conn, work_order_id)?;
    if let Some(reason) = opts.accept_structure.filter(|r| !r.is_empty()) {
        let text = pytext::strip(reason);
        if text.chars().count() < 12 {
            return Ok((
                json!({"ok": false, "error":
                    "A structural exception needs a reason a later reader can weigh. Say why \
                     this work order is correctly sized despite the invariant.",
                    "work_order_id": work_order_id}),
                notes,
            ));
        }
        let now = env.now();
        match artifacts::set_wo_artifact(
            &conn,
            work_order_id,
            "operator_decision",
            text,
            "structure_exception",
            &now,
            None,
        ) {
            Ok(true) => {}
            Ok(false) => {
                return Ok((
                    json!({"ok": false, "error":
                        "The structural exception could not be recorded: this authority's \
                         schema predates the artifact table. Without the record the close \
                         gate will refuse again, so the reason has to land before \
                         --accept-structure means anything. Release the migration with `ds \
                         migrate activate`, then re-run.",
                        "work_order_id": work_order_id}),
                    notes,
                ))
            }
            Err(ds_authority::AuthorityError::Sqlite(e)) => {
                return Ok((
                    json!({"ok": false, "error": format!(
                        "The structural exception could not be recorded ({}: {}). Without the \
                         record the close gate will refuse again with the same message, so \
                         the reason has to land before --accept-structure means anything. If \
                         the authority is busy, re-run this once it is writable.",
                        ds_authority::error::py_exception_class(&e),
                        ds_authority::error::py_message(&e)),
                        "work_order_id": work_order_id}),
                    notes,
                ))
            }
            Err(other) => return Err(other.into()),
        }
    }

    let now = env.now();
    let context = render_context(&brief, &now);
    if !artifacts::set_wo_artifact(&conn, work_order_id, "context", &context, "", &now, None)? {
        return Err(DoorError::Runtime(
            "work-order context artifact table is missing; migrate the authority".into(),
        ));
    }

    let stamped = match existing_boundary {
        Some(mut b) => {
            b.insert("recorded".into(), json!(true));
            b
        }
        None => {
            let root = roots::resolve_project_root(&env.db, work_order_id)
                .unwrap_or_else(|| opts.source_root.to_path_buf());
            boundary::record(env, work_order_id, Some(&root), &now)
        }
    };
    let recorded = stamped
        .get("recorded")
        .map(boundary::truthy)
        .unwrap_or(false);
    let record_error = stamped
        .get("record_error")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    if record_error.contains("already exists") && !recorded {
        return Ok((
            json!({"ok": false,
                "error": "checkout binding could not be recorded; work order was not started",
                "detail": stamped.get("record_error").cloned().unwrap_or(Value::Null)}),
            notes,
        ));
    }

    let trace = authored_trace(
        &[
            ("work_order_id", json!(work_order_id)),
            ("milestone_id", opt(&brief.milestone_id)),
            ("project_id", opt(&brief.project_id)),
        ],
        opts.actor,
    );
    // The domain key comes first, then the keys as the door spells them.
    let doc = emit::envelope(
        env,
        "work_order.started",
        json!({
            "work_order_id": work_order_id,
            "title": opt(&brief.title),
            "type": brief.type_id,
            "project_id": opt(&brief.project_id),
        }),
        "info",
        trace,
        &now,
    );
    let _ = emit::spool_event(env, &doc);
    let _ = open(env).and_then(|c| {
        c.execute(
            "UPDATE business_work_orders SET status = ?, started_at = ?, updated_at = ?, \
             last_updated_at = ? WHERE work_order_id = ?",
            rusqlite::params!["in_progress", now, now, now, work_order_id],
        )
        .map_err(Into::into)
    });

    let mut result = Map::new();
    result.insert("ok".into(), json!(true));
    result.insert("work_order_id".into(), json!(work_order_id));
    result.insert("title".into(), opt(&brief.title));
    result.insert("type".into(), json!(brief.type_id));
    result.insert("project_id".into(), opt(&brief.project_id));
    result.insert("context_path".into(), Value::Null);
    result.insert("context_in_authority".into(), json!(true));
    if !structure.is_empty() {
        let messages: Vec<String> = structure.iter().map(|v| v.message.clone()).collect();
        result.insert(
            "structure_warning".into(),
            json!(render_structure_warning(&messages)),
        );
        result.insert(
            "structure_violations".into(),
            Value::Array(
                structure
                    .iter()
                    .map(|v| json!({"scope": v.scope, "found": v.found, "required": v.required}))
                    .collect(),
            ),
        );
    }
    if out_of_order > 0 {
        result.insert(
            "out_of_milestone_order".into(),
            json!(format!(
                "{out_of_order} work order(s) in earlier milestones are still open. That is \
                 allowed \u{2014} milestone order is a hint, declared dependencies are the \
                 constraint \u{2014} but if this work truly depends on any of them, record it \
                 with 'ds work-order add-dep' so the gate can enforce it."
            )),
        );
    }

    // The executor an escalation designates (`ds_escalations`), else the default.
    let escalation = Connection::open(&env.db).ok().and_then(|c| {
        c.query_row(
            "SELECT work_order_id, escalation_level, retry_count, designated_executor, \
             last_reason FROM ds_escalations WHERE work_order_id = ?",
            [work_order_id],
            |r| {
                Ok((
                    r.get::<_, Option<i64>>(1)?,
                    r.get::<_, Option<i64>>(2)?,
                    r.get::<_, Option<String>>(3)?,
                ))
            },
        )
        .optional()
        .ok()
        .flatten()
    });
    let designated = escalation
        .as_ref()
        .and_then(|(_, _, ex)| ex.clone())
        .filter(|e| !e.is_empty());
    result.insert(
        "executor".into(),
        json!(designated.clone().unwrap_or_else(|| "sonnet".into())),
    );
    if let Some((level, retry, executor)) = &escalation {
        if level.unwrap_or(0) >= 1 {
            result.insert(
                "escalation".into(),
                json!({"level": level, "designated_executor": executor, "retry_count": retry}),
            );
        }
    }

    if !seq_blockers.is_empty() {
        let line = blockers_line(&seq_blockers);
        result.insert(
            "sequence_warning".into(),
            json!(format!(
                "WARNING: {} earlier WO(s) in this milestone are not closed: {line}. Proceeding.",
                seq_blockers.len()
            )),
        );
        result.insert(
            "sequence_blockers".into(),
            Value::Array(seq_blockers.clone()),
        );
        notes.stderr.push(format!(
            "WARNING: {} earlier WO(s) in this milestone are not closed: {line}. Proceeding.",
            seq_blockers.len()
        ));
    }

    result.insert(
        "delivery_boundary".into(),
        json!({
            "start_commit": stamped.get("start_commit").cloned().unwrap_or(Value::Null),
            "recorded": stamped.get("recorded").cloned().unwrap_or(Value::Null),
            "repo_root": stamped.get("repo_root").cloned().unwrap_or(Value::Null),
            "checkout_bound": stamped.get("checkout_bound").cloned().unwrap_or(json!(false)),
        }),
    );
    let why = |k: &str| stamped.get(k).filter(|v| boundary::truthy(v)).map(py_str);
    if let Some(reason) = why("start_commit_reason").or_else(|| why("record_error")) {
        result.insert(
            "delivery_boundary_note".into(),
            json!(format!(
                "no start commit was stamped for this work order ({reason}). Verify will fall \
                 back to locating the change set by commit-message search, which fails for \
                 squash merges, reworded titles and unpushed work."
            )),
        );
    }
    Ok((Value::Object(result), notes))
}
