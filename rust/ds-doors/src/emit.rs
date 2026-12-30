//! Event emission: `CanonicalEventEnvelope(...).to_dict()`, `spool.writer.write_event` and the
//! synchronous tick (`core.projections.runner.sync_tick`) that follows it in the doors that
//! want the row readable on return.

use serde_json::{json, Map, Value};

use crate::Env;

/// The envelope Python's dataclass `to_dict()` produces, keys in its order.
pub fn envelope(
    env: &Env,
    event_type: &str,
    payload: Value,
    severity: &str,
    trace: Value,
    now: &str,
) -> Value {
    let mut m = Map::new();
    m.insert("event_id".into(), json!(env.new_id()));
    m.insert("event_type".into(), json!(event_type));
    m.insert("timestamp".into(), json!(now));
    m.insert("schema_version".into(), json!(1));
    m.insert("session_id".into(), Value::Null);
    m.insert("project_id".into(), Value::Null);
    m.insert("severity".into(), json!(severity));
    m.insert("confidence".into(), json!("exact"));
    m.insert("trace".into(), trace);
    m.insert("payload".into(), payload);
    m.insert("source_type".into(), json!("confirmed"));
    m.insert("raw_prompt_retained".into(), json!(false));
    m.insert("raw_tool_output_retained".into(), json!(false));
    Value::Object(m)
}

/// The SDLC trace every door stamps: `domain`, the attribution keys it has, the status, and
/// `mcp_client` when a client named itself. `keys` keeps the order the door spells them in.
pub fn sdlc_trace(keys: &[(&str, Value)], actor: Option<&str>) -> Value {
    trace_of(keys, actor, false)
}

/// `sdlc_trace` for a write that starts, completes or closes work: Python stamps these with
/// `author_trace()`, the run that made the write. The Rust doors run only outside a launched run
/// (inside one they decline and Python answers), and outside one that run is `unknown`, which is
/// what Python stamps there. It goes before `mcp_client`, where Python's `**author_trace(actor)`
/// puts it.
pub fn authored_trace(keys: &[(&str, Value)], actor: Option<&str>) -> Value {
    trace_of(keys, actor, true)
}

fn trace_of(keys: &[(&str, Value)], actor: Option<&str>, authored: bool) -> Value {
    let mut m = Map::new();
    m.insert("domain".into(), json!("sdlc"));
    for (k, v) in keys {
        m.insert((*k).to_string(), v.clone());
    }
    m.insert("attribution_status".into(), json!("fully_attributed"));
    if authored {
        m.insert("author_run".into(), json!("unknown"));
    }
    if let Some(actor) = actor.filter(|a| !a.is_empty()) {
        m.insert("mcp_client".into(), json!(actor));
    }
    Value::Object(m)
}

/// `spool.writer.write_event`: `Ok` or Python's `f"{type(exc).__name__}: {exc}"`, whole.
pub fn spool_event_full(env: &Env, envelope: &Value) -> Result<(), String> {
    match ds_spool::write_event(envelope, &env.spool_root) {
        Ok(_) => Ok(()),
        Err(e @ ds_spool::SpoolError::MissingPayloadKeys { .. }) => Err(format!("ValueError: {e}")),
        Err(ds_spool::SpoolError::Io(e)) => Err(format!("OSError: {e}")),
        Err(other) => Err(format!("Exception: {other}")),
    }
}

/// `spool_event_full`, cut to Python's `[:200]`.
pub fn spool_event(env: &Env, envelope: &Value) -> Result<(), String> {
    spool_event_full(env, envelope).map_err(|text| text.chars().take(200).collect())
}

/// `sync_tick`: ingest the pending spool files, then run one cycle of the six projections.
/// Neither step raises; a failure is left for the next cycle, as in Python.
///
/// Not done here: Python's tick also refreshes the DuckDB `events_fact`, which is a derived
/// read store and is rebuilt from the canonical events on the next derive.
pub fn sync_tick(env: &Env) {
    let _ = ds_spool::ingest(&env.spool_root, &env.db);
    let Ok(conn) =
        rusqlite::Connection::open_with_flags(&env.db, rusqlite::OpenFlags::SQLITE_OPEN_READ_WRITE)
    else {
        return;
    };
    let _ = conn.busy_timeout(std::time::Duration::from_secs(30));
    let _ = conn.pragma_update(None, "foreign_keys", "ON");
    if let Ok(engine) = ds_projections::Engine::new(&conn, ds_projections::builtin()) {
        let _ = engine.run_cycle_at(None, env.instant());
    }
}
