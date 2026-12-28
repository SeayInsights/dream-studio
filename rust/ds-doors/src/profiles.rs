//! `ds profile` (`core/profiles/mutations.py`, `core/profiles/queries.py`,
//! `interfaces/cli/commands/profile.py`): create, switch, list, show.
//!
//! Profiles are written directly (there is no profile projection: nothing replays
//! `profile.*` events), and an event is spooled beside the write for the audit trail. Python
//! spools it and does NOT run the projection tick, so the event stays in `events/spool/`
//! until the next ingest; so does this port.

use ds_authority::pytext;
use rusqlite::{OptionalExtension, Transaction};
use serde_json::{json, Value};

use crate::common::{emit_sdlc, object, refusal, rows};
use crate::{open, Env, Result};

const COLUMNS: &str =
    "profile_id, client_id, name, claude_config_dir, mcp_client_name, status, created_at, updated_at";

/// `create_profile`.
pub fn create_profile(
    env: &Env,
    name: &str,
    client_id: &str,
    claude_config_dir: Option<&str>,
    mcp_client_name: Option<&str>,
) -> Result<Value> {
    let conn = open(env)?;
    let now = env.now();
    let profile_id = env.new_id();
    let tx = conn.unchecked_transaction()?;
    let valid: Vec<String> = {
        let mut stmt = tx.prepare("SELECT client_id FROM business_clients ORDER BY client_id")?;
        let r = stmt
            .query_map([], |r| r.get::<_, String>(0))?
            .collect::<std::result::Result<_, _>>()?;
        r
    };
    if !valid.iter().any(|v| v == client_id) {
        let listed = if valid.is_empty() {
            "(none registered)".to_string()
        } else {
            valid.join(", ")
        };
        return Ok(refusal(format!(
            "client_id {} is not a registered client. Valid: {listed}.",
            pytext::repr_str(client_id)
        )));
    }
    tx.execute(
        "INSERT INTO business_profiles \
         (profile_id, client_id, name, claude_config_dir, mcp_client_name, status, \
          created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'active', ?, ?)",
        rusqlite::params![
            profile_id,
            client_id,
            name,
            claude_config_dir,
            mcp_client_name,
            now,
            now
        ],
    )?;
    tx.commit()?;

    // Best effort in Python (a failure is logged as a diagnostic and the result stays ok).
    let _ = emit_sdlc(
        env,
        "profile.created",
        object(vec![
            ("profile_id", json!(profile_id)),
            ("client_id", json!(client_id)),
            ("name", json!(name)),
        ]),
        &[("profile_id", json!(profile_id))],
        &now,
    );
    Ok(object(vec![
        ("ok", json!(true)),
        ("profile_id", json!(profile_id)),
        ("client_id", json!(client_id)),
        ("name", json!(name)),
        ("status", json!("active")),
        ("created_at", json!(now)),
    ]))
}

fn displaced(tx: &Transaction<'_>) -> Result<Vec<String>> {
    let mut stmt =
        tx.prepare("SELECT profile_id FROM business_profiles WHERE status = 'active'")?;
    let r = stmt
        .query_map([], |r| r.get::<_, String>(0))?
        .collect::<std::result::Result<_, _>>()?;
    Ok(r)
}

/// `switch_active_profile`: pause every active profile, activate this one, then spool a
/// `profile.deactivated` per displaced id and a `profile.activated`.
pub fn switch_active_profile(env: &Env, profile_id: &str) -> Result<Value> {
    let conn = open(env)?;
    let now = env.now();
    let tx = conn.unchecked_transaction()?;
    let known: Option<String> = tx
        .query_row(
            "SELECT profile_id FROM business_profiles WHERE profile_id = ?",
            [profile_id],
            |r| r.get(0),
        )
        .optional()?;
    if known.is_none() {
        return Ok(refusal(format!("Profile not found: {profile_id}")));
    }
    let displaced_ids = displaced(&tx)?;
    tx.execute(
        "UPDATE business_profiles SET status = 'paused' WHERE status = 'active'",
        [],
    )?;
    tx.execute(
        "UPDATE business_profiles SET status = 'active', updated_at = ? WHERE profile_id = ?",
        rusqlite::params![now, profile_id],
    )?;
    tx.commit()?;
    drop(conn);

    // One try block in Python: the first failed write stops the rest.
    let mut events: Vec<(&str, &str)> = displaced_ids
        .iter()
        .map(|d| ("profile.deactivated", d.as_str()))
        .collect();
    events.push(("profile.activated", profile_id));
    for (event_type, id) in events {
        if emit_sdlc(
            env,
            event_type,
            object(vec![("profile_id", json!(id))]),
            &[("profile_id", json!(id))],
            &now,
        )
        .is_err()
        {
            break;
        }
    }
    Ok(object(vec![
        ("ok", json!(true)),
        ("profile_id", json!(profile_id)),
        ("status", json!("active")),
    ]))
}

/// `list_profiles` (archived ones excluded) as `ds profile list` prints it.
pub fn list_command(env: &Env) -> Result<Value> {
    let conn = open(env)?;
    let profiles = rows(
        &conn,
        &format!(
            "SELECT {COLUMNS} FROM business_profiles WHERE status != 'archived' \
             ORDER BY updated_at DESC"
        ),
        [],
    )?;
    Ok(object(vec![
        ("ok", json!(true)),
        (
            "profiles",
            Value::Array(profiles.into_iter().map(Value::Object).collect()),
        ),
    ]))
}

/// `ds profile show`: the active profile, or the message that there is none.
pub fn show_command(env: &Env) -> Result<Value> {
    let conn = open(env)?;
    let found = rows(
        &conn,
        &format!(
            "SELECT {COLUMNS} FROM business_profiles WHERE status = 'active' \
             ORDER BY updated_at DESC LIMIT 1"
        ),
        [],
    )?;
    Ok(match found.into_iter().next() {
        None => object(vec![
            ("ok", json!(true)),
            ("profile", Value::Null),
            ("message", json!("No active profile.")),
        ]),
        Some(profile) => object(vec![
            ("ok", json!(true)),
            ("profile", Value::Object(profile)),
        ]),
    })
}
