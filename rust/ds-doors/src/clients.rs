//! `ds client` (`core/clients/mutations.py`, `core/clients/queries.py`,
//! `interfaces/cli/commands/client.py`): the five event-emitting doors (create, archive, delete,
//! attach, detach) and the two plain reads (list, show).
//!
//! Every mutation emits one canonical event, then runs the projection tick so the row is
//! readable on return (`_emit`: Python's write failure is not caught, the tick's is). None of
//! them looks at the authority first: archiving a client that does not exist answers `ok`.
//!
//! Not ported, left to Python (see `rust/CUTOVER.md`): `fit-check` (the lexical fit in
//! `core/projects/milestone_fit.py`), `cost` and `backfill-events` (the attribution roll-ups,
//! which read the analytics store and the transcripts).

use rusqlite::Connection;
use serde_json::{json, Value};

use crate::common::{emit_sdlc, object, rows_json};
use crate::emit;
use crate::{open, DoorError, Env, Result};

/// `DEFAULT_CLIENT_ID`: where `detach` sends a project.
pub const DEFAULT_CLIENT_ID: &str = "seayinsights";

/// `slugify_client`: lowercase, every run of characters outside `a-z0-9` one dash, no dash at
/// either end; an empty result is the first eight hex digits of a fresh UUID.
pub fn slugify_client(env: &Env, name: &str) -> String {
    let mut slug = String::new();
    let mut pending_dash = false;
    for c in name.to_lowercase().chars() {
        if c.is_ascii_lowercase() || c.is_ascii_digit() {
            if pending_dash && !slug.is_empty() {
                slug.push('-');
            }
            pending_dash = false;
            slug.push(c);
        } else {
            pending_dash = true;
        }
    }
    if slug.is_empty() {
        return env.new_id().replace('-', "").chars().take(8).collect();
    }
    slug
}

/// `_emit`: write the event, then tick. A failed write is Python's traceback.
fn emit_and_tick(
    env: &Env,
    event_type: &str,
    payload: Value,
    keys: &[(&str, Value)],
    at: &str,
) -> Result<()> {
    emit_sdlc(env, event_type, payload, keys, at).map_err(|e| {
        DoorError::Runtime(format!(
            "{event_type} could not be written to the spool: {e}"
        ))
    })?;
    emit::sync_tick(env);
    Ok(())
}

/// `create_client`: emit `client.created`.
pub fn create_client(env: &Env, name: &str, description: &str) -> Result<Value> {
    let cid = slugify_client(env, name);
    let now = env.now();
    emit_and_tick(
        env,
        "client.created",
        object(vec![
            ("client_id", json!(cid)),
            ("name", json!(name)),
            ("description", json!(description)),
        ]),
        &[],
        &now,
    )?;
    Ok(object(vec![
        ("ok", json!(true)),
        ("client_id", json!(cid)),
        ("name", json!(name)),
    ]))
}

fn set_status(env: &Env, event_type: &str, client_id: &str, status: &str) -> Result<Value> {
    let now = env.now();
    emit_and_tick(
        env,
        event_type,
        object(vec![("client_id", json!(client_id))]),
        &[],
        &now,
    )?;
    Ok(object(vec![
        ("ok", json!(true)),
        ("client_id", json!(client_id)),
        ("status", json!(status)),
    ]))
}

/// `archive_client`: emit `client.archived`.
pub fn archive_client(env: &Env, client_id: &str) -> Result<Value> {
    set_status(env, "client.archived", client_id, "archived")
}

/// `delete_client`: emit `client.deleted` (a soft delete: the row stays).
pub fn delete_client(env: &Env, client_id: &str) -> Result<Value> {
    set_status(env, "client.deleted", client_id, "deleted")
}

/// `assign_project_client` with the default attribution status.
pub fn assign_project_client(env: &Env, project_id: &str, client_id: &str) -> Result<Value> {
    let now = env.now();
    emit_and_tick(
        env,
        "project.client_assigned",
        object(vec![
            ("project_id", json!(project_id)),
            ("client_id", json!(client_id)),
        ]),
        &[("project_id", json!(project_id))],
        &now,
    )?;
    Ok(object(vec![
        ("ok", json!(true)),
        ("project_id", json!(project_id)),
        ("client_id", json!(client_id)),
    ]))
}

/// `detach_project_client`: reassign to the default client.
pub fn detach_project_client(env: &Env, project_id: &str) -> Result<Value> {
    assign_project_client(env, project_id, DEFAULT_CLIENT_ID)
}

/// `list_clients`.
pub fn list_clients(conn: &Connection, include_archived: bool) -> Result<Vec<Value>> {
    let mut sql = "SELECT client_id, name, description, status FROM business_clients".to_string();
    if !include_archived {
        sql.push_str(" WHERE status = 'active'");
    }
    sql.push_str(" ORDER BY name");
    rows_json(conn, &sql, [])
}

/// `ds client list`: `{"ok": true, "clients": [...]}`.
pub fn list_command(env: &Env, include_archived: bool) -> Result<Value> {
    let conn = open(env)?;
    Ok(object(vec![
        ("ok", json!(true)),
        (
            "clients",
            Value::Array(list_clients(&conn, include_archived)?),
        ),
    ]))
}

/// `projects_for_client`.
pub fn projects_for_client(conn: &Connection, client_id: &str) -> Result<Vec<Value>> {
    rows_json(
        conn,
        "SELECT project_id, name, status FROM business_projects \
         WHERE client_id = ? AND status NOT IN ('deleted') ORDER BY name",
        [client_id],
    )
}

/// `ds client show`: the client with its projects, or the not-found refusal.
pub fn show_command(env: &Env, client_id: &str) -> Result<Value> {
    let conn = open(env)?;
    let found = crate::common::rows(
        &conn,
        "SELECT client_id, name, description, status FROM business_clients WHERE client_id = ?",
        [client_id],
    )?;
    let Some(mut client) = found.into_iter().next() else {
        return Ok(crate::common::refusal(format!(
            "client not found: {client_id}"
        )));
    };
    client.insert(
        "projects".into(),
        Value::Array(projects_for_client(&conn, client_id)?),
    );
    Ok(object(vec![
        ("ok", json!(true)),
        ("client", Value::Object(client)),
    ]))
}
