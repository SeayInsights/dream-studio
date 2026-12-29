//! The linked SPARK core, called through the C ABI: the recorded vectors end to end from JSON
//! text, the ABI edge cases the vectors do not reach (an out-of-range field is refused as
//! BadInput and the core is not run, never read as something else), and concurrent callers
//! with no lock.
#![cfg(feature = "ada")]
use ds_kernel_spark::model::{Entry, EventIn, Value, Verdict};
use ds_kernel_spark::spark::{self, Error, Taxonomy};
use ds_kernel_spark::vectors;
use std::path::PathBuf;

fn spark_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../kernel/spark")
}

fn good_event() -> EventIn {
    let s = |k: &str, v: &str| Entry {
        key: k.into(),
        value: Value::Str(v.into()),
    };
    EventIn {
        top: vec![
            s("event_id", "123e4567-e89b-12d3-a456-426614174000"),
            s("event_type", "agent.execution.completed"),
            s("timestamp", "2026-02-01T10:00:00Z"),
            Entry {
                key: b"trace".to_vec(),
                value: Value::Object { nonempty: true },
            },
            s("severity", "info"),
            Entry {
                key: b"payload".to_vec(),
                value: Value::Object { nonempty: true },
            },
        ],
        trace: vec![s("project_id", "p1")],
        actor: vec![],
        overflow: false,
    }
}

fn tax() -> Taxonomy {
    Taxonomy::new(&[b"agent.execution.completed".to_vec()])
}

#[test]
fn accepts_a_good_event() {
    assert_eq!(
        spark::validate(&good_event(), &tax()).unwrap(),
        Verdict::Accepted
    );
}

#[test]
fn nan_number_is_bad_input_not_a_verdict() {
    let mut e = good_event();
    e.top.push(Entry {
        key: b"confidence_score".to_vec(),
        value: Value::Number(f64::NAN),
    });
    assert!(matches!(spark::validate(&e, &tax()), Err(Error::BadInput)));
}

#[test]
fn infinity_is_clamped_by_the_edge_then_refused_by_the_rule() {
    let mut e = good_event();
    e.top.push(Entry {
        key: b"confidence_score".to_vec(),
        value: Value::Number(f64::INFINITY),
    });
    // clamped to 1e308, outside 0..1: the schema rule fails, the event is refused
    match spark::validate(&e, &tax()).unwrap() {
        Verdict::Refused(r) => assert_eq!(r, vec![2]), // SCHEMA_INVALID
        v => panic!("{v:?}"),
    }
}

#[test]
fn oversize_string_and_too_many_keys_fail_closed() {
    let mut e = good_event();
    e.top[4] = Entry {
        key: b"severity".to_vec(),
        value: Value::Str(vec![b'a'; 129]),
    };
    assert_eq!(spark::validate(&e, &tax()).unwrap(), Verdict::TooLarge);
    let mut e = good_event();
    for i in 0..20 {
        e.top.push(Entry {
            key: format!("k{i}").into_bytes(),
            value: Value::Null,
        });
    }
    assert_eq!(spark::validate(&e, &tax()).unwrap(), Verdict::TooLarge);
}

#[test]
fn route_name_over_128_bytes_is_unregistered_over_record() {
    let r = spark::Routes::new(&[(b"a.b.c".to_vec(), true, false)]);
    let d = spark::route_lookup(&r, &[b'x'; 200]).unwrap();
    assert!(!d.registered && d.business && d.ai);
    let d = spark::route_lookup(&r, b"a.b.c").unwrap();
    assert!(d.registered && d.business && !d.ai);
}

#[test]
fn uuid_and_timestamp_over_128_bytes_are_bad_input() {
    assert!(matches!(spark::uuid_ok(&[b'a'; 129]), Err(Error::BadInput)));
    assert!(matches!(
        spark::timestamp_ok(&[b'1'; 129]),
        Err(Error::BadInput)
    ));
}

/// The 122 recorded event vectors, from JSON text to a verdict: `events.jsonl` is parsed with
/// serde_json, converted by `convert::event_from_json` (the real edge, not the test-only reader of
/// the flattened `EV` records), validated by the linked SPARK core, and the verdict is compared
/// with the one recorded in `vectors.tsv`.
#[test]
fn vectors_replay_through_the_json_conversion() {
    let dir = spark_dir();
    let tsv = vectors::parse(&std::fs::read_to_string(dir.join("vectors.tsv")).unwrap());
    let jsonl =
        vectors::parse_events_jsonl(&std::fs::read_to_string(dir.join("events.jsonl")).unwrap());
    assert_eq!(jsonl.len(), 122, "expected 122 event vectors");
    assert_eq!(jsonl.len(), tsv.events.len());
    let tax = Taxonomy::new(&tsv.taxonomy);
    for (je, tv) in jsonl.iter().zip(&tsv.events) {
        assert_eq!(
            je.expected, tv.expected,
            "event {}: expected verdict differs between files",
            je.id
        );
        let got = spark::validate_json(&je.event, &tax)
            .unwrap_or_else(|e| panic!("event {}: {e:?}", je.id));
        assert_eq!(got.describe(), je.expected, "event {}", je.id);
    }
}

/// The core is callable from many threads at once with no lock: it has no Ada secondary stack
/// and no global state (`restrictions.adc`; with the stack, the same eight threads without a lock
/// crashed 3 of 3 runs on Windows with an unhandled Ada exception, exit code 0x20474343). Eight
/// threads, 20,000 calls each, every answer checked.
#[test]
fn unserialised_threads_hazard() {
    let tax = std::sync::Arc::new(tax());
    let hs: Vec<_> = (0..8)
        .map(|_| {
            let tax = tax.clone();
            std::thread::spawn(move || {
                let e = good_event();
                for _ in 0..20000 {
                    assert_eq!(spark::validate(&e, &tax).unwrap(), Verdict::Accepted);
                }
            })
        })
        .collect();
    for h in hs {
        h.join().unwrap();
    }
}

/// Stack: one call needs the 14 KB event, 34 KB taxonomy copy (and 70 KB for a route table)
/// on the Ada side. Run on a thread with a deliberately small stack to find the floor.
#[test]
fn works_on_a_256k_stack() {
    std::thread::Builder::new()
        .stack_size(256 * 1024)
        .spawn(|| {
            let e = good_event();
            let t = tax(); // the Box lives on the heap; the Ada copy lands on this stack
            assert_eq!(spark::validate(&e, &t).unwrap(), Verdict::Accepted);
            let r = spark::Routes::new(&[(b"a.b.c".to_vec(), true, true)]);
            assert!(spark::route_lookup(&r, b"a.b.c").unwrap().registered);
        })
        .unwrap()
        .join()
        .unwrap();
}
