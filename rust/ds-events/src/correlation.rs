//! Port of `spool.ingestor._extract_correlation_ids` and `core.correlation.composer.compose`.

use serde_json::{Map, Value};

use crate::error::{EventsError, Result};

/// Canonical order and prefix of each context level, outermost first.
const COMPONENTS: [(&str, &str); 6] = [
    ("session", "sess"),
    ("workflow", "wf"),
    ("skill", "skill"),
    ("agent", "agent"),
    ("hook", "hook"),
    ("tool", "tool"),
];

/// Python's `str(value)` for the JSON types an id can plausibly have.
///
/// Strings, integers, booleans. A float or a container is refused rather than formatted
/// differently from Python: a correlation id that differs between the two writers would
/// split one session's events in two.
fn py_str(v: &Value) -> Result<String> {
    match v {
        Value::String(s) => Ok(s.clone()),
        Value::Bool(true) => Ok("True".into()),
        Value::Bool(false) => Ok("False".into()),
        Value::Number(n) if n.is_i64() || n.is_u64() => Ok(n.to_string()),
        other => Err(EventsError::UnsupportedId(other.to_string())),
    }
}

/// `compose({...})`: `sess-<id>:wf-<id>:...`, only the non-null parts, in canonical order.
pub fn compose(parts: &[(&str, Option<&Value>); 6]) -> Result<Option<String>> {
    let mut segments = Vec::new();
    for (entity, prefix) in COMPONENTS {
        let value = parts
            .iter()
            .find(|(k, _)| *k == entity)
            .and_then(|(_, v)| *v);
        if let Some(v) = value {
            segments.push(format!("{prefix}-{}", py_str(v)?));
        }
    }
    Ok(if segments.is_empty() {
        None
    } else {
        Some(segments.join(":"))
    })
}

/// A JSON object, or the empty one: Python parses a string, and anything that is not a
/// dict after that becomes `{}`.
pub fn object_or_empty(v: Option<&Value>) -> Map<String, Value> {
    match v {
        Some(Value::Object(m)) => m.clone(),
        Some(Value::String(s)) => match serde_json::from_str::<Value>(s) {
            Ok(Value::Object(m)) => m,
            _ => Map::new(),
        },
        _ => Map::new(),
    }
}

/// Python `_first(*candidates)`: the first candidate that is not `None`.
///
/// JSON `null` is Python `None`, a missing key is `None`; an empty string is not.
fn first<'a>(candidates: &[Option<&'a Value>]) -> Option<&'a Value> {
    candidates.iter().copied().flatten().find(|v| !v.is_null())
}

#[derive(Debug, Default, Clone, PartialEq)]
pub struct CorrelationIds {
    pub session_id: Option<Value>,
    pub project_id: Option<Value>,
    pub workflow_id: Option<Value>,
    pub skill_id: Option<Value>,
    pub agent_id: Option<Value>,
    pub hook_id: Option<Value>,
    pub tool_id: Option<Value>,
    pub model_id: Option<Value>,
    pub adapter_id: Option<Value>,
    pub correlation_id: Option<String>,
}

/// Pull the context ids out of an envelope: top-level fields, then `trace`, then `payload`.
pub fn extract_correlation_ids(envelope: &Value) -> Result<CorrelationIds> {
    let trace = object_or_empty(envelope.get("trace"));
    let payload = object_or_empty(envelope.get("payload"));
    let env = |k: &str| envelope.get(k);

    let session_id = first(&[
        env("session_id"),
        trace.get("session_id"),
        payload.get("session_id"),
    ]);
    let project_id = first(&[
        env("project_id"),
        trace.get("project_id"),
        payload.get("project_id"),
    ]);
    let workflow_id = first(&[
        trace.get("workflow_id"),
        trace.get("stream_id"),
        payload.get("workflow_id"),
    ]);
    let skill_id = first(&[trace.get("skill_id"), trace.get("skill_specifier")]);
    let agent_id = first(&[trace.get("agent_id"), payload.get("agent_id")]);
    let hook_id = trace.get("hook_id").filter(|v| !v.is_null());
    let tool_id = trace.get("tool_id").filter(|v| !v.is_null());
    // Emitters write the model to payload.model, not trace.model_id.
    let model_id = first(&[trace.get("model_id"), payload.get("model")]);
    let adapter_id = trace.get("adapter_id").filter(|v| !v.is_null());

    let correlation_id = compose(&[
        ("session", session_id),
        ("workflow", workflow_id),
        ("skill", skill_id),
        ("agent", agent_id),
        ("hook", hook_id),
        ("tool", tool_id),
    ])?;

    Ok(CorrelationIds {
        session_id: session_id.cloned(),
        project_id: project_id.cloned(),
        workflow_id: workflow_id.cloned(),
        skill_id: skill_id.cloned(),
        agent_id: agent_id.cloned(),
        hook_id: hook_id.cloned(),
        tool_id: tool_id.cloned(),
        model_id: model_id.cloned(),
        adapter_id: adapter_id.cloned(),
        correlation_id,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn compose_orders_segments_and_skips_nulls() {
        let (s, k) = (json!("abc"), json!("ds-scan"));
        let got = compose(&[
            ("session", Some(&s)),
            ("workflow", None),
            ("skill", Some(&k)),
            ("agent", None),
            ("hook", None),
            ("tool", None),
        ])
        .unwrap();
        assert_eq!(got.as_deref(), Some("sess-abc:skill-ds-scan"));
    }

    #[test]
    fn nothing_to_compose_is_none() {
        let got = compose(&[
            ("session", None),
            ("workflow", None),
            ("skill", None),
            ("agent", None),
            ("hook", None),
            ("tool", None),
        ])
        .unwrap();
        assert_eq!(got, None);
    }

    #[test]
    fn priority_is_envelope_then_trace_then_payload() {
        let env = json!({
            "session_id": "top",
            "trace": {"session_id": "trace", "project_id": "tp"},
            "payload": {"session_id": "pay", "project_id": "pp", "model": "m1"},
        });
        let ids = extract_correlation_ids(&env).unwrap();
        assert_eq!(ids.session_id, Some(json!("top")));
        assert_eq!(ids.project_id, Some(json!("tp")));
        assert_eq!(ids.model_id, Some(json!("m1")));
        assert_eq!(ids.correlation_id.as_deref(), Some("sess-top"));
    }

    #[test]
    fn an_empty_string_is_a_value_and_null_is_not() {
        let env =
            json!({"trace": {"session_id": null, "hook_id": ""}, "payload": {"session_id": "p"}});
        let ids = extract_correlation_ids(&env).unwrap();
        assert_eq!(ids.session_id, Some(json!("p")));
        assert_eq!(ids.hook_id, Some(json!("")));
        assert_eq!(ids.correlation_id.as_deref(), Some("sess-p:hook-"));
    }

    #[test]
    fn a_trace_given_as_json_text_is_parsed_and_junk_becomes_empty() {
        let env = json!({"trace": "{\"session_id\": \"s\"}"});
        assert_eq!(
            extract_correlation_ids(&env).unwrap().session_id,
            Some(json!("s"))
        );
        let env = json!({"trace": "not json", "payload": [1]});
        assert_eq!(
            extract_correlation_ids(&env).unwrap(),
            CorrelationIds::default()
        );
    }

    #[test]
    fn integers_and_booleans_format_like_python_and_floats_are_refused() {
        let env = json!({"trace": {"session_id": 7, "agent_id": true}});
        assert_eq!(
            extract_correlation_ids(&env)
                .unwrap()
                .correlation_id
                .as_deref(),
            Some("sess-7:agent-True")
        );
        let env = json!({"trace": {"session_id": 1.5}});
        assert!(extract_correlation_ids(&env).is_err());
    }
}
