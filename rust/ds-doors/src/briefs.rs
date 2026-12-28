//! `ds design-brief` (`core/design_briefs/{mutations,queries}.py`,
//! `interfaces/cli/commands/design_brief.py`): create, lock, update, set-system and show.
//!
//! The mutations are emit-only: the design-brief projection is the sole writer of
//! `business_design_briefs`, so each door spools its event, runs the projection tick and reads
//! the row back to confirm the event landed (a door that printed success for a brief the next
//! command cannot find is the defect Python's own docstring names).
//!
//! Not ported, left to Python (see `rust/CUTOVER.md`): `reviewed-no-change`, which reports the
//! brief's currency and that reads the work-order type registry (pack manifests).

use ds_authority::pytext;
use rusqlite::{Connection, OptionalExtension};
use serde_json::{json, Value};

use crate::common::{emit_sdlc, exc_message, object, refusal};
use crate::emit;
use crate::{open, Env, Result};

pub const VALID_DESIGN_SYSTEMS: &[&str] = &[
    "brutalist-bold",
    "editorial-modern",
    "executive-clean",
    "playful-rounded",
    "tech-minimal",
];

/// Sorted, as Python prints `sorted(BRIEF_UPDATABLE_FIELDS)`.
pub const UPDATABLE_FIELDS: &[&str] = &[
    "audience",
    "brand_tokens",
    "design_system",
    "font_pairing",
    "purpose",
    "raw_output",
    "tone",
];

struct Brief {
    status: Option<String>,
    project_id: Option<String>,
    /// The extra column asked for (`updated_at`, or a field), when there was one.
    extra: Option<Option<String>>,
}

/// `_read_brief` for at most one extra column. `column` is one of the allow-listed names.
fn read_brief(conn: &Connection, brief_id: &str, column: Option<&str>) -> Result<Option<Brief>> {
    let sql = match column {
        Some(c) => {
            format!("SELECT status, project_id, {c} FROM business_design_briefs WHERE brief_id = ?")
        }
        None => "SELECT status, project_id FROM business_design_briefs WHERE brief_id = ?".into(),
    };
    Ok(conn
        .query_row(&sql, [brief_id], |r| {
            Ok(Brief {
                status: r.get(0)?,
                project_id: r.get(1)?,
                extra: match column {
                    Some(_) => Some(r.get(2)?),
                    None => None,
                },
            })
        })
        .optional()?)
}

fn opt(v: &Option<String>) -> Value {
    v.as_ref().map(|s| json!(s)).unwrap_or(Value::Null)
}

/// `_emit`: spool the event, tick the projections.
fn emit_and_tick(
    env: &Env,
    event_type: &str,
    brief_id: &str,
    project_id: &Option<String>,
    payload: Value,
    now: &str,
) -> std::result::Result<(), String> {
    emit_sdlc(
        env,
        event_type,
        payload,
        &[
            ("project_id", opt(project_id)),
            ("brief_id", json!(brief_id)),
        ],
        now,
    )?;
    emit::sync_tick(env);
    Ok(())
}

/// `_not_applied`.
fn not_applied(event_type: &str, brief_id: &str) -> Value {
    refusal(format!(
        "{event_type} for brief {brief_id} was emitted but is not in the read model after the \
         projection ran (database locked, a failed ingest, or a project that is not \
         registered). The event stays queued in the spool and is applied when the projection \
         next runs; check `ds design-brief show` before retrying."
    ))
}

const NEXT_STEP: &str = "Invoke website:discover with --work-order <wo_id> to populate the brief";

/// `create_design_brief`.
pub fn create_design_brief(env: &Env, project_id: &str) -> Result<Value> {
    let conn = open(env)?;
    let known: Option<i64> = conn
        .query_row(
            "SELECT 1 FROM business_projects WHERE project_id = ?",
            [project_id],
            |r| r.get(0),
        )
        .optional()?;
    let newest: Option<(Option<String>, Option<String>, Option<String>)> = conn
        .query_row(
            "SELECT brief_id, status, created_at FROM business_design_briefs \
             WHERE project_id = ? ORDER BY created_at DESC LIMIT 1",
            [project_id],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .optional()?;
    if known.is_none() {
        return Ok(refusal(format!("Project not found: {project_id}")));
    }
    if let Some((brief_id, status, created_at)) = &newest {
        if status.as_deref() == Some("draft") {
            return Ok(object(vec![
                ("ok", json!(true)),
                ("created", json!(false)),
                ("brief_id", opt(brief_id)),
                ("project_id", json!(project_id)),
                ("status", json!("draft")),
                ("created_at", opt(created_at)),
                (
                    "message",
                    json!("A draft brief already exists for this project; not creating another."),
                ),
                ("next_step", json!(NEXT_STEP)),
            ]));
        }
    }
    let brief_id = env.new_id();
    let now = env.now();
    if let Err(e) = emit_and_tick(
        env,
        "design_brief.created",
        &brief_id,
        &Some(project_id.to_string()),
        object(vec![
            ("brief_id", json!(brief_id)),
            ("project_id", json!(project_id)),
            ("status", json!("draft")),
        ]),
        &now,
    ) {
        return Ok(refusal(format!(
            "design_brief.created not emitted: {}",
            exc_message(&e)
        )));
    }
    if read_brief(&conn, &brief_id, None)?.is_none() {
        return Ok(not_applied("design_brief.created", &brief_id));
    }
    Ok(object(vec![
        ("ok", json!(true)),
        ("created", json!(true)),
        ("brief_id", json!(brief_id)),
        ("project_id", json!(project_id)),
        ("status", json!("draft")),
        ("created_at", json!(now)),
        ("next_step", json!(NEXT_STEP)),
    ]))
}

/// `lock_design_brief`.
pub fn lock_design_brief(env: &Env, brief_id: &str) -> Result<Value> {
    let conn = open(env)?;
    let now = env.now();
    let Some(row) = read_brief(&conn, brief_id, Some("updated_at"))? else {
        return Ok(refusal(format!("Brief not found: {brief_id}")));
    };
    let updated_at = row.extra.clone().flatten();
    if row.status.as_deref() == Some("locked") {
        let since = updated_at.clone().unwrap_or_else(|| "None".into());
        return Ok(object(vec![
            ("ok", json!(true)),
            ("brief_id", json!(brief_id)),
            ("status", json!("locked")),
            ("locked_at", opt(&updated_at)),
            (
                "message",
                json!(format!(
                    "Brief {brief_id} is already locked (since {since}); the lock time is \
                     unchanged. To record that a stale brief still holds, use `ds design-brief \
                     reviewed-no-change`."
                )),
            ),
        ]));
    }
    if let Err(e) = emit_and_tick(
        env,
        "design_brief.locked",
        brief_id,
        &row.project_id,
        object(vec![("brief_id", json!(brief_id))]),
        &now,
    ) {
        return Ok(refusal(format!(
            "design_brief.locked not emitted: {}",
            exc_message(&e)
        )));
    }
    match read_brief(&conn, brief_id, None)? {
        Some(after) if after.status.as_deref() == Some("locked") => Ok(object(vec![
            ("ok", json!(true)),
            ("brief_id", json!(brief_id)),
            ("status", json!("locked")),
            ("locked_at", json!(now)),
        ])),
        _ => Ok(not_applied("design_brief.locked", brief_id)),
    }
}

/// `_emit_field_update`: `Some(error document)`, or `None` when the update landed.
fn emit_field_update(env: &Env, brief_id: &str, field: &str, value: &str) -> Result<Option<Value>> {
    let conn = open(env)?;
    let Some(row) = read_brief(&conn, brief_id, None)? else {
        return Ok(Some(refusal(format!("Brief not found: {brief_id}"))));
    };
    if row.status.as_deref() == Some("locked") {
        return Ok(Some(refusal("Brief is locked and cannot be updated")));
    }
    let now = env.now();
    if let Err(e) = emit_and_tick(
        env,
        "design_brief.updated",
        brief_id,
        &row.project_id,
        object(vec![
            ("brief_id", json!(brief_id)),
            ("field", json!(field)),
            ("new_value", json!(value)),
        ]),
        &now,
    ) {
        return Ok(Some(refusal(format!(
            "design_brief.updated not emitted: {}",
            exc_message(&e)
        ))));
    }
    let landed = matches!(
        read_brief(&conn, brief_id, Some(field))?,
        Some(Brief { extra: Some(Some(v)), .. }) if v == value
    );
    if !landed {
        return Ok(Some(not_applied("design_brief.updated", brief_id)));
    }
    Ok(None)
}

/// `update_design_brief_field`.
pub fn update_design_brief_field(
    env: &Env,
    brief_id: &str,
    field: &str,
    value: &str,
) -> Result<Value> {
    if !UPDATABLE_FIELDS.contains(&field) {
        return Ok(refusal(format!(
            "Unknown field: {field}. Valid fields: {}",
            py_list(UPDATABLE_FIELDS)
        )));
    }
    if let Some(failure) = emit_field_update(env, brief_id, field, value)? {
        return Ok(failure);
    }
    Ok(object(vec![
        ("ok", json!(true)),
        ("brief_id", json!(brief_id)),
        ("field", json!(field)),
        ("value", json!(value)),
    ]))
}

/// `set_design_system`.
pub fn set_design_system(env: &Env, brief_id: &str, system_name: &str) -> Result<Value> {
    if !VALID_DESIGN_SYSTEMS.contains(&system_name) {
        return Ok(refusal(format!(
            "Invalid design system: {system_name}. Valid values: {}",
            py_list(VALID_DESIGN_SYSTEMS)
        )));
    }
    if let Some(failure) = emit_field_update(env, brief_id, "design_system", system_name)? {
        return Ok(failure);
    }
    Ok(object(vec![
        ("ok", json!(true)),
        ("brief_id", json!(brief_id)),
        ("design_system", json!(system_name)),
    ]))
}

/// `str(list_of_str)`: `['a', 'b']`.
fn py_list(items: &[&str]) -> String {
    let inner: Vec<String> = items.iter().map(|i| pytext::repr_str(i)).collect();
    format!("[{}]", inner.join(", "))
}

/// `get_design_brief`.
pub fn get_design_brief(env: &Env, project_id: &str) -> Result<Value> {
    let conn = open(env)?;
    let rows = crate::common::rows(
        &conn,
        "SELECT brief_id, status, purpose, audience, tone, design_system, font_pairing, \
         brand_tokens, raw_output, created_at, updated_at FROM business_design_briefs \
         WHERE project_id = ? ORDER BY created_at DESC LIMIT 1",
        [project_id],
    )?;
    let Some(row) = rows.into_iter().next() else {
        return Ok(object(vec![
            ("ok", json!(true)),
            ("project_id", json!(project_id)),
            ("brief", Value::Null),
            (
                "message",
                json!(format!(
                    "No design brief. Create one: ds design-brief create {project_id}."
                )),
            ),
        ]));
    };
    let status_label = if row["status"] == json!("locked") {
        "LOCKED"
    } else {
        "DRAFT \u{2014} not yet locked"
    };
    let get = |k: &str| row[k].clone();
    Ok(object(vec![
        ("ok", json!(true)),
        ("brief_id", get("brief_id")),
        ("project_id", json!(project_id)),
        ("status", json!(format!("Status: {status_label}"))),
        ("purpose", get("purpose")),
        ("audience", get("audience")),
        ("tone", get("tone")),
        ("design_system", get("design_system")),
        ("font_pairing", get("font_pairing")),
        ("brand_tokens", get("brand_tokens")),
        ("created_at", get("created_at")),
        ("updated_at", get("updated_at")),
    ]))
}
