//! `core/work_orders/delivery_boundary.py` and `range_attribution.record_commit_ownership`:
//! the bookkeeping a work order stamps while it moves, for a work order that is not bound to
//! a checkout.

use std::path::Path;

use ds_authority::artifacts::{self, Provenance};
use rusqlite::{Connection, OptionalExtension};
use serde_json::{json, Map, Value};

use crate::gitx;
use crate::pyfmt::dumps_indent2;
use crate::roots::py_path_str;
use crate::{sqlite_exc_text, Env};

const INSTANCE_KEY: &str = "delivery_boundary";
const BINDING_KEY: &str = "checkout_binding_marker";
const OWNERSHIP_KEY: &str = "owned_commits";

/// Python truthiness of a JSON value.
pub fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// `read_delivery_boundary`: the recorded boundary, `None` when none was ever stamped or it
/// cannot be read.
pub fn read(conn: &Connection, work_order_id: &str) -> Option<Map<String, Value>> {
    let raw = artifacts::get_wo_artifact(conn, work_order_id, "report", INSTANCE_KEY).ok()??;
    match serde_json::from_str::<Value>(&raw).ok()? {
        Value::Object(m) => Some(m),
        _ => None,
    }
}

/// `_boundary_transaction`: a connection of its own, `BEGIN IMMEDIATE`, a two-second wait.
fn transaction(env: &Env) -> rusqlite::Result<Connection> {
    let conn = Connection::open_with_flags(
        &env.db,
        rusqlite::OpenFlags::SQLITE_OPEN_READ_WRITE | rusqlite::OpenFlags::SQLITE_OPEN_URI,
    )?;
    conn.busy_timeout(std::time::Duration::from_secs(2))?;
    conn.execute_batch("BEGIN IMMEDIATE")?;
    Ok(conn)
}

fn store(
    env: &Env,
    conn: &Connection,
    work_order_id: &str,
    content: &str,
    generator: &str,
    project_root: Option<&Path>,
    now: &str,
) -> ds_authority::Result<bool> {
    let sha = gitx::head_sha(project_root);
    let prov = Provenance {
        generator,
        head_commit_sha: sha.as_deref(),
        created_at: now,
    };
    let _ = env;
    artifacts::set_wo_artifact(
        conn,
        work_order_id,
        "report",
        content,
        INSTANCE_KEY,
        now,
        Some(&prov),
    )
}

fn authority_text(e: &ds_authority::AuthorityError) -> String {
    match e {
        ds_authority::AuthorityError::Sqlite(e) => sqlite_exc_text(e),
        other => crate::exc_text("RuntimeError", &other.to_string()),
    }
}

/// `record_delivery_boundary` for an unbound start: stamp where the work order began.
pub fn record(
    env: &Env,
    work_order_id: &str,
    repo_root: Option<&Path>,
    now: &str,
) -> Map<String, Value> {
    let (sha, reason) = gitx::git_head(repo_root.or(env.cwd.as_deref()));
    let mut boundary = Map::new();
    boundary.insert("work_order_id".into(), json!(work_order_id));
    boundary.insert("start_commit".into(), json!(sha));
    boundary.insert("started_at".into(), json!(now));
    boundary.insert(
        "repo_root".into(),
        repo_root
            .map(|p| json!(py_path_str(p)))
            .unwrap_or(Value::Null),
    );
    boundary.insert("checkout_bound".into(), json!(false));
    if let Some(reason) = reason {
        boundary.insert("start_commit_reason".into(), json!(reason));
    }

    let attempt = || -> Result<Result<Map<String, Value>, bool>, String> {
        let conn = transaction(env).map_err(|e| sqlite_exc_text(&e))?;
        let outcome = (|| -> Result<Result<Map<String, Value>, bool>, String> {
            let previous = read(&conn, work_order_id);
            let bound_row: Option<i64> = match conn
                .query_row(
                    "SELECT checkout_bound FROM business_work_orders WHERE work_order_id = ?",
                    [work_order_id],
                    |r| r.get::<_, Option<i64>>(0),
                )
                .optional()
            {
                Ok(v) => v.flatten(),
                Err(e)
                    if e.to_string()
                        .to_lowercase()
                        .contains("no such column: checkout_bound") =>
                {
                    None
                }
                Err(e) => return Err(sqlite_exc_text(&e)),
            };
            let marker_row = conn
                .query_row(
                    "SELECT 1 FROM business_work_order_artifacts WHERE work_order_id = ? \
                     AND kind = 'report' AND instance_key = ?",
                    rusqlite::params![work_order_id, BINDING_KEY],
                    |_| Ok(()),
                )
                .optional()
                .map_err(|e| sqlite_exc_text(&e))?
                .is_some();
            if previous.is_some() || marker_row || bound_row.unwrap_or(0) != 0 {
                if let Some(prev) = &previous {
                    let same_root = prev.get("repo_root") == boundary.get("repo_root");
                    let prev_bound = prev.get("checkout_bound").map(truthy).unwrap_or(false);
                    if same_root && !prev_bound && !marker_row {
                        let mut out = prev.clone();
                        out.insert("recorded".into(), json!(true));
                        return Ok(Ok(out));
                    }
                }
                return Ok(Err(false));
            }
            let stored = store(
                env,
                &conn,
                work_order_id,
                &dumps_indent2(&Value::Object(boundary.clone())),
                "ds work-order start (delivery boundary)",
                repo_root,
                now,
            )
            .map_err(|e| authority_text(&e))?;
            let mut out = boundary.clone();
            out.insert("recorded".into(), json!(stored));
            Ok(Ok(out))
        })();
        match outcome {
            Ok(v) => {
                conn.execute_batch("COMMIT")
                    .map_err(|e| sqlite_exc_text(&e))?;
                Ok(v)
            }
            Err(e) => {
                let _ = conn.execute_batch("ROLLBACK");
                Err(e)
            }
        }
    };
    match attempt() {
        Ok(Ok(out)) => out,
        Ok(Err(_)) => {
            boundary.insert("recorded".into(), json!(false));
            boundary.insert(
                "record_error".into(),
                json!("delivery boundary already exists; use bind-checkout to correct it"),
            );
            boundary
        }
        Err(text) => {
            boundary.insert("recorded".into(), json!(false));
            boundary.insert("record_error".into(), json!(text));
            boundary
        }
    }
}

/// `record_delivery_boundary_end` for an unbound work order: pin where the work finished.
/// Returns Python's dict: the boundary with `end_commit`/`ended_at`/`end_recorded`, or a
/// `{recorded: false, reason}` / `{end_recorded: false, end_record_error}` refusal.
pub fn record_end(
    env: &Env,
    work_order_id: &str,
    repo_root: Option<&Path>,
    now: &str,
) -> Map<String, Value> {
    let fail = |key: &str, text: String, flag: &str| {
        let mut m = Map::new();
        m.insert(flag.into(), json!(false));
        m.insert(key.into(), json!(text));
        m
    };
    let conn = match transaction(env) {
        Ok(c) => c,
        Err(e) => return fail("end_record_error", sqlite_exc_text(&e), "end_recorded"),
    };
    let result = (|| -> Result<Map<String, Value>, Map<String, Value>> {
        let mut boundary = read(&conn, work_order_id).unwrap_or_default();
        if boundary.is_empty() {
            return Err(fail(
                "reason",
                "no delivery boundary to close -- this work order started before boundaries \
                 were stamped"
                    .into(),
                "recorded",
            ));
        }
        let (sha, reason) = gitx::git_head(repo_root.or(env.cwd.as_deref()));
        boundary.insert("end_commit".into(), json!(sha));
        boundary.insert("ended_at".into(), json!(now));
        if let Some(reason) = reason {
            boundary.insert("end_commit_reason".into(), json!(reason));
        }
        let stored = store(
            env,
            &conn,
            work_order_id,
            &dumps_indent2(&Value::Object(boundary.clone())),
            "ds work-order close (delivery boundary end)",
            repo_root,
            now,
        )
        .map_err(|e| fail("end_record_error", authority_text(&e), "end_recorded"))?;
        if !stored {
            return Err(fail(
                "end_record_error",
                crate::exc_text("RuntimeError", "delivery boundary could not be recorded"),
                "end_recorded",
            ));
        }
        boundary.insert("end_recorded".into(), json!(true));
        Ok(boundary)
    })();
    match result {
        Ok(b) => match conn.execute_batch("COMMIT") {
            Ok(()) => b,
            Err(e) => fail("end_record_error", sqlite_exc_text(&e), "end_recorded"),
        },
        Err(m) => {
            let _ = conn.execute_batch("ROLLBACK");
            m
        }
    }
}

// ---- commit ownership -----------------------------------------------------------------

/// `CommitOwnershipNotRecorded`.
fn not_recorded(message: &str) -> String {
    crate::exc_text("CommitOwnershipNotRecorded", message)
}

fn commits_of(raw: &str) -> Option<Vec<String>> {
    let payload: Value = serde_json::from_str(raw).ok()?;
    let list = payload.get("commits")?.as_array()?;
    list.iter().map(|c| c.as_str().map(String::from)).collect()
}

/// `read_owned_commits`: the commits this work order recorded, oldest first.
fn read_owned(conn: &Connection, work_order_id: &str) -> Vec<String> {
    let raw = artifacts::get_wo_artifact(conn, work_order_id, "report", OWNERSHIP_KEY)
        .ok()
        .flatten();
    let Some(raw) = raw.filter(|r| !r.is_empty()) else {
        return Vec::new();
    };
    let Ok(payload) = serde_json::from_str::<Value>(&raw) else {
        return Vec::new();
    };
    match payload.get("commits").and_then(Value::as_array) {
        Some(list) => list
            .iter()
            .filter_map(|c| c.as_str().map(String::from))
            .collect(),
        None => Vec::new(),
    }
}

/// `_ownership_index(strict=True)`: every commit another work order owns.
fn others_owned(db: &Path, exclude: &str) -> Result<std::collections::HashSet<String>, String> {
    let unreadable = || not_recorded("other work order ownership could not be read");
    let conn = Connection::open_with_flags(
        db,
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY | rusqlite::OpenFlags::SQLITE_OPEN_URI,
    )
    .map_err(|_| unreadable())?;
    let mut stmt = conn
        .prepare(
            "SELECT work_order_id, content FROM business_work_order_artifacts \
             WHERE instance_key = ?",
        )
        .map_err(|_| unreadable())?;
    let rows: Vec<(String, Option<String>)> = stmt
        .query_map([OWNERSHIP_KEY], |r| Ok((r.get(0)?, r.get(1)?)))
        .map_err(|_| unreadable())?
        .collect::<Result<_, _>>()
        .map_err(|_| unreadable())?;
    let mut out = std::collections::HashSet::new();
    for (wo, raw) in rows {
        if wo == exclude {
            continue;
        }
        let bad = || {
            not_recorded(&format!(
                "other work order ownership is unreadable for {wo}"
            ))
        };
        let raw = raw.filter(|r| !r.is_empty()).ok_or_else(bad)?;
        let mut payload: Value = serde_json::from_str(&raw).map_err(|_| bad())?;
        if let Some(inner) = payload.get("content").and_then(Value::as_str) {
            payload = serde_json::from_str(inner).map_err(|_| bad())?;
        }
        let commits = commits_of(&payload.to_string()).ok_or_else(bad)?;
        out.extend(commits);
    }
    Ok(out)
}

/// `_first_parent_commits_in(expr)` (strict): newest first.
fn first_parent_commits(expr: &str, repo_root: &Path) -> Result<Vec<String>, String> {
    let out = gitx::run(
        Some(repo_root),
        &["log", "--first-parent", "--format=%H", expr],
        std::time::Duration::from_secs(15),
    )
    .map_err(|_| not_recorded("git commit enumeration could not run"))?;
    if out.code != 0 {
        return Err(not_recorded("git commit enumeration failed"));
    }
    Ok(out
        .stdout
        .lines()
        .map(str::trim)
        .filter(|l| !l.is_empty())
        .map(String::from)
        .collect())
}

/// `record_commit_ownership`: append the commits made since the last stamp to the work
/// order's own list. `Err` carries Python's `f"{type}: {msg}"[:200]`.
pub fn record_ownership(
    env: &Env,
    work_order_id: &str,
    repo_root: Option<&Path>,
    now: &str,
) -> Result<Vec<String>, String> {
    let Some(repo_root) = repo_root else {
        return Ok(Vec::new());
    };
    let conn = Connection::open_with_flags(
        &env.db,
        rusqlite::OpenFlags::SQLITE_OPEN_READ_WRITE | rusqlite::OpenFlags::SQLITE_OPEN_URI,
    )
    .map_err(|e| sqlite_exc_text(&e))?;
    let _ = conn.busy_timeout(std::time::Duration::from_secs(2));
    let known = read_owned(&conn, work_order_id);
    let start = match known.last() {
        Some(last) => Some(last.clone()),
        None => read(&conn, work_order_id)
            .and_then(|b| b.get("start_commit").cloned())
            .and_then(|v| v.as_str().map(String::from)),
    };
    let Some(start) = start.filter(|s| !s.is_empty()) else {
        return Ok(Vec::new());
    };
    let others = others_owned(&env.db, work_order_id)?;
    let fresh: Vec<String> = first_parent_commits(&format!("{start}..HEAD"), repo_root)?
        .into_iter()
        .rev()
        .filter(|sha| !known.contains(sha) && !others.contains(sha))
        .collect();
    if fresh.is_empty() {
        return Ok(Vec::new());
    }
    let mut all = known;
    all.extend(fresh.iter().cloned());
    let content = dumps_indent2(&json!({ "commits": all }));
    let sha = gitx::head_sha(Some(repo_root));
    let prov = Provenance {
        generator: "ds work-order (commit ownership)",
        head_commit_sha: sha.as_deref(),
        created_at: now,
    };
    match artifacts::set_wo_artifact(
        &conn,
        work_order_id,
        "report",
        &content,
        OWNERSHIP_KEY,
        now,
        Some(&prov),
    ) {
        Ok(true) => Ok(fresh),
        Ok(false) => Err(not_recorded(&format!(
            "{} commit(s) could not be recorded as owned: the artifact table is absent on \
             this authority.",
            fresh.len()
        ))),
        Err(e) => Err(not_recorded(&format!(
            "{} commit(s) could not be recorded as owned ({}). Attribution will grade this \
             range at full width until they are.",
            fresh.len(),
            authority_text(&e)
        ))),
    }
}
