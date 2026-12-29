//! The JSON edge, without the Ada core: `convert::event_from_json` must produce exactly the
//! records that `vectors.tsv` recorded for each of the 122 events, so the verdicts recorded there
//! are the verdicts of the JSON events in `events.jsonl`.
use ds_kernel_spark::convert::{event_from_json, ConvertError};
use ds_kernel_spark::model::{Entry, EventIn, Value};
use ds_kernel_spark::vectors;
use serde_json::json;
use std::path::PathBuf;

fn spark_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../kernel/spark")
}

/// serde_json keeps keys sorted and a record file keeps them in the order written; the core does
/// not look at order, so compare as sets.
fn sorted(mut v: Vec<Entry>) -> Vec<(Vec<u8>, String)> {
    v.sort_by(|a, b| a.key.cmp(&b.key));
    v.into_iter()
        .map(|e| (e.key, format!("{:?}", e.value)))
        .collect()
}

fn same(a: &EventIn, b: &EventIn) -> bool {
    sorted(a.top.clone()) == sorted(b.top.clone())
        && sorted(a.trace.clone()) == sorted(b.trace.clone())
        && sorted(a.actor.clone()) == sorted(b.actor.clone())
}

#[test]
fn every_json_vector_converts_to_the_recorded_records() {
    let dir = spark_dir();
    let tsv = vectors::parse(&std::fs::read_to_string(dir.join("vectors.tsv")).unwrap());
    let jsonl =
        vectors::parse_events_jsonl(&std::fs::read_to_string(dir.join("events.jsonl")).unwrap());
    assert_eq!(jsonl.len(), 122);
    assert_eq!(jsonl.len(), tsv.events.len());
    let mut compared = 0;
    for (je, tv) in jsonl.iter().zip(&tsv.events) {
        assert_eq!(je.expected, tv.expected, "event {}", je.id);
        let got = event_from_json(&je.event).unwrap();
        if tv.event.overflow {
            // The one synthetic over-size vector is recorded as a bare OVERFLOW flag; its JSON
            // carries the 129-byte string, which `spark::validate` turns into the same flag.
            assert!(got
                .top
                .iter()
                .any(|e| matches!(&e.value, Value::Str(s) if s.len() > 128)));
            continue;
        }
        assert!(
            same(&got, &tv.event),
            "event {}: {:?} vs {:?}",
            je.id,
            got,
            tv.event
        );
        compared += 1;
    }
    assert_eq!(compared, 121);
}

#[test]
fn only_an_object_is_an_event() {
    for v in [json!(null), json!([1]), json!("x"), json!(3), json!(true)] {
        assert_eq!(event_from_json(&v).unwrap_err(), ConvertError::NotAnObject);
    }
}

#[test]
fn trace_and_actor_contents_are_read_only_when_they_are_objects() {
    let e = event_from_json(&json!({"trace": {"project_id": "p"}, "actor": [1]})).unwrap();
    assert_eq!(e.trace.len(), 1);
    assert!(e.actor.is_empty());
    assert!(matches!(
        e.top.iter().find(|x| x.key == b"actor").unwrap().value,
        Value::Array { nonempty: true }
    ));
}
