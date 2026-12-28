//! `ds gate record`: one turn's gate decisions, without the tool input
//! (`core/telemetry/session_gate.py` behind `interfaces/cli/ds_gate.py`).
//!
//! Validates the decision list, counts allows, denies and owner confirmations, writes one
//! `session.gate.summary` event to the spool under the report token and ingests the spool, then
//! prints the stored summary with `json.dumps`. The declines are the ones `usage` has (a report
//! token that is not a plain file name, an authority that is not there) plus a decision text
//! nested deeper than Python's recursion limit would parse.

use ds_authority::pyjson::{self, PyJson};
use serde_json::{json, Map, Value};

use crate::usage::{declines_file_name, plain, spool_and_ingest, token_envelope, Outcome};
use crate::{DoorError, Env, Result};

const SESSION_MAX: usize = 128;
const TOKEN_MAX: usize = 80;
const TOOL_MAX: usize = 128;
const MAX_DECISIONS: usize = 64;
const SHAPES: &[&str] = &[
    "read_files",
    "edit_files",
    "run_commands",
    "network",
    "git_commit",
    "git_push",
    "dream_studio",
    "agent_tools",
    "handoffs",
    "connections",
    "unknown",
];
const PROFILES: &[&str] = &["reviewer", "builder", "research", "custom"];
const KEYS: &[&str] = &["tool", "argument_shape", "decision", "owner_confirmed"];

/// Nesting beyond this is a `RecursionError` in Python's parser (the limit is about 1,000
/// frames); the port stops short of finding out where.
const MAX_NESTING: usize = 100;

/// What `ds gate record` was asked to record.
pub struct GateReport<'a> {
    pub session_id: &'a str,
    pub report_token: &'a str,
    /// The `--decisions` text, parsed here as `decisions_from_text` does.
    pub decisions: &'a str,
    pub profile: Option<&'a str>,
    pub project_id: Option<&'a str>,
}

/// How deeply the brackets of a JSON text nest, ignoring what is inside strings.
fn nesting(text: &str) -> usize {
    let (mut depth, mut max, mut in_str, mut esc) = (0usize, 0usize, false, false);
    for c in text.chars() {
        if in_str {
            if esc {
                esc = false;
            } else if c == '\\' {
                esc = true;
            } else if c == '"' {
                in_str = false;
            }
        } else {
            match c {
                '"' => in_str = true,
                '[' | '{' => {
                    depth += 1;
                    max = max.max(depth);
                }
                ']' | '}' => depth = depth.saturating_sub(1),
                _ => {}
            }
        }
    }
    max
}

/// `_decision`: one stored decision, or the sentence `GateRejected` carries.
fn decision(item: &PyJson) -> std::result::Result<Value, String> {
    let PyJson::Dict(pairs) = item else {
        return Err(
            "a decision carries the tool, its capability, the decision, and whether a person confirmed it"
                .into(),
        );
    };
    let same_keys =
        pairs.len() == KEYS.len() && KEYS.iter().all(|k| pairs.iter().any(|(pk, _)| pk == k));
    if !same_keys {
        return Err(
            "a decision carries the tool, its capability, the decision, and whether a person confirmed it"
                .into(),
        );
    }
    let get = |k: &str| item.get(k).expect("the key set was checked");
    let (PyJson::Str(tool), PyJson::Str(shape), PyJson::Str(decision)) =
        (get("tool"), get("argument_shape"), get("decision"))
    else {
        return Err("tool, argument_shape, and decision must be text".into());
    };
    let PyJson::Bool(confirmed) = get("owner_confirmed") else {
        return Err("owner_confirmed must be true or false".into());
    };
    if !SHAPES.contains(&shape.as_str()) {
        return Err("argument_shape must be a capability or unknown".into());
    }
    if decision != "allow" && decision != "deny" {
        return Err("decision must be allow or deny".into());
    }
    Ok(json!({
        "tool": plain(tool, TOOL_MAX, "tool")?,
        "argument_shape": shape,
        "decision": decision,
        "owner_confirmed": confirmed,
    }))
}

/// `cmd_gate_record`: parse the decisions text, then `record_session_gate`.
pub fn record(env: &Env, r: &GateReport<'_>) -> Result<Outcome> {
    macro_rules! reject {
        ($e:expr) => {
            match $e {
                Ok(v) => v,
                Err(msg) => return Ok(Outcome::Rejected(msg)),
            }
        };
    }
    if nesting(r.decisions) > MAX_NESTING {
        return Err(DoorError::Refused(
            "the decisions text nests deeper than this port parses".into(),
        ));
    }
    // CPython refuses an integer of more than 4,300 digits with a `ValueError` that is not a
    // `JSONDecodeError`, so the traceback is Python's alone.
    if r.decisions
        .split(|c: char| !c.is_ascii_digit())
        .any(|run| run.len() > 4000)
    {
        return Err(DoorError::Refused(
            "the decisions text holds an integer past CPython's digit limit".into(),
        ));
    }
    let parsed = match pyjson::loads(r.decisions) {
        Ok(v) => v,
        Err(pyjson::LoadError::Unsupported(why)) => {
            return Err(DoorError::Refused(format!("decisions: {why}")))
        }
        Err(_) => return Ok(Outcome::Rejected("decisions must be a JSON list".into())),
    };
    let PyJson::List(items) = parsed else {
        return Ok(Outcome::Rejected("decisions must be a JSON list".into()));
    };

    let session_id = reject!(plain(r.session_id, SESSION_MAX, "session"));
    let token = reject!(plain(r.report_token, TOKEN_MAX, "report token"));
    let project_id = match r.project_id {
        Some(p) => Some(reject!(plain(p, SESSION_MAX, "project"))),
        None => None,
    };
    let profile = match r.profile {
        Some(p) => {
            let p = reject!(plain(p, SESSION_MAX, "profile"));
            if !PROFILES.contains(&p.as_str()) {
                return Ok(Outcome::Rejected(
                    "profile must be reviewer, builder, research, or custom".into(),
                ));
            }
            Some(p)
        }
        None => None,
    };
    if items.is_empty() {
        return Ok(Outcome::Rejected(
            "a turn with no decisions is not recorded".into(),
        ));
    }
    if items.len() > MAX_DECISIONS {
        return Ok(Outcome::Rejected(format!(
            "a turn records at most {MAX_DECISIONS} decisions"
        )));
    }
    let mut stored = Vec::with_capacity(items.len());
    for item in &items {
        stored.push(reject!(decision(item)));
    }
    if let Some(why) = declines_file_name(&token) {
        return Err(DoorError::Refused(why));
    }
    if !env.db.exists() {
        return Err(DoorError::Refused(
            "the authority does not exist; Python decides what ingesting into none means".into(),
        ));
    }

    let count = |f: &dyn Fn(&Value) -> bool| stored.iter().filter(|d| f(d)).count();
    let allow = count(&|d| d["decision"] == "allow");
    let deny = count(&|d| d["decision"] == "deny");
    let owner = count(&|d| d["owner_confirmed"] == true);
    let mut payload = Map::new();
    payload.insert("report_token".into(), json!(token));
    payload.insert("decisions".into(), Value::Array(stored));
    payload.insert("allow_count".into(), json!(allow));
    payload.insert("deny_count".into(), json!(deny));
    payload.insert("ask_count".into(), json!(0));
    payload.insert("owner_count".into(), json!(owner));
    if let Some(p) = &profile {
        payload.insert("profile".into(), json!(p));
    }
    let mut trace = Map::new();
    trace.insert("session_id".into(), json!(session_id));
    trace.insert(
        "attribution_status".into(),
        json!(if project_id.is_some() {
            "partial"
        } else {
            "orphan"
        }),
    );
    if let Some(p) = &project_id {
        trace.insert("project_id".into(), json!(p));
    }
    let envelope = token_envelope(
        env,
        "session.gate.summary",
        &token,
        &session_id,
        project_id.as_deref(),
        Value::Object(payload),
        Value::Object(trace),
    );
    spool_and_ingest(env, &envelope)?;

    let summary = json!({
        "event_id": token,
        "session_id": session_id,
        "project_id": project_id,
        "profile": profile,
        "allow_count": allow,
        "deny_count": deny,
        "ask_count": 0,
        "owner_count": owner,
    });
    Ok(Outcome::Recorded(ds_events::pyjson::dumps(&summary)))
}
