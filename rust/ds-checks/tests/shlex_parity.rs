//! `ds_checks::shlex::split` against `shlex.split`, over every string up to six characters
//! drawn from an alphabet that holds each character the state machine treats specially, and
//! over 60,000 longer pseudo-random ones (fixed seed).

mod common;

use common::{py, usable_python};
use ds_checks::shlex::split;
use serde_json::{json, Value};

const PY_SPLIT: &str = r#"
import json, shlex, sys
cases = json.load(open(sys.argv[1], encoding="utf-8"))
out = []
for s in cases:
    try:
        out.append([True, shlex.split(s)])
    except ValueError as e:
        out.append([False, str(e)])
sys.stdout.reconfigure(encoding="utf-8")
print(json.dumps(out, ensure_ascii=False))
"#;

const ALPHABET: [char; 9] = ['a', ' ', '\t', '\n', '\r', '\'', '"', '\\', '\u{e9}'];

fn every_string(max_len: usize) -> Vec<String> {
    let mut all = vec![String::new()];
    let mut layer = vec![String::new()];
    for _ in 0..max_len {
        let mut next = Vec::with_capacity(layer.len() * ALPHABET.len());
        for base in &layer {
            for c in ALPHABET {
                let mut s = base.clone();
                s.push(c);
                next.push(s);
            }
        }
        all.extend(next.iter().cloned());
        layer = next;
    }
    all
}

fn pseudo_random(count: usize) -> Vec<String> {
    let mut state: u64 = 0x2545_f491_4f6c_dd1d;
    let mut next = move || {
        state ^= state << 13;
        state ^= state >> 7;
        state ^= state << 17;
        state
    };
    let extra = [
        '#',
        'b',
        '-',
        '=',
        '\u{2014}',
        '\u{1f600}',
        '\u{0b}',
        '\u{a0}',
    ];
    (0..count)
        .map(|_| {
            let len = (next() % 24) as usize;
            (0..len)
                .map(|_| {
                    let r = next() as usize % (ALPHABET.len() + extra.len());
                    if r < ALPHABET.len() {
                        ALPHABET[r]
                    } else {
                        extra[r - ALPHABET.len()]
                    }
                })
                .collect()
        })
        .collect()
}

#[test]
fn split_matches_python() {
    let Some(exe) = usable_python() else { return };
    let mut cases = every_string(6);
    cases.extend(pseudo_random(60_000));
    let dir = tempfile::tempdir().unwrap();
    let file = dir.path().join("cases.json");
    std::fs::write(&file, json!(cases).to_string()).unwrap();
    let out = py(&exe, PY_SPLIT, &[file.to_str().unwrap()]).unwrap();
    let expected: Vec<Value> = serde_json::from_str(out.trim()).unwrap();
    assert_eq!(expected.len(), cases.len());

    let mut errors = 0;
    for (case, want) in cases.iter().zip(&expected) {
        let got = match split(case) {
            Ok(tokens) => json!([true, tokens]),
            Err(message) => {
                errors += 1;
                json!([false, message])
            }
        };
        assert_eq!(&got, want, "shlex.split({case:?})");
    }
    assert!(cases.len() > 500_000, "the corpus is the size it claims");
    assert!(errors > 1000, "the error paths are exercised ({errors})");
}
