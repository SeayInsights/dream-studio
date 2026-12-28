//! The Python builtins the close-gate wording leans on, compared with Python itself:
//! `repr(str)` over every Unicode scalar value, `str.strip` / `str.splitlines` over every
//! character, `repr(float)` and `format(f, ".2f")` over a few thousand doubles, and
//! `json.loads` (value or error sentence) over valid documents and thousands of mutilated ones.
//! Skipped, with a message, when no Python 3.11+ that can import `core` is found.

mod common;

use ds_authority::pyjson::{self, LoadError};
use ds_authority::pytext;
use serde_json::{json, Value};

const PY_TEXT: &str = r#"
import json, sys, unicodedata
items = json.load(open(sys.argv[1], encoding='utf-8'))
out = []
for s in items:
    cats = unicodedata.category(s) if len(s) == 1 else ''
    out.append([repr(s), s.strip(), s.lstrip(), s.splitlines(), cats])
sys.stdout.reconfigure(encoding='utf-8')
print(json.dumps(out))
"#;

const PY_FLOAT: &str = r#"
import json, struct, sys
bits = json.load(open(sys.argv[1], encoding='utf-8'))
out = []
for b in bits:
    f = struct.unpack('<d', struct.pack('<Q', b))[0]
    out.append([repr(f), format(f, '.2f')])
print(json.dumps(out))
"#;

const PY_JSON: &str = r#"
import json, sys
docs = json.load(open(sys.argv[1], encoding='utf-8'))
out = []
for d in docs:
    try:
        v = json.loads(d)
        out.append(["ok", repr(v), json.dumps(d)])
    except ValueError as e:
        out.append(["err", str(e), json.dumps(d)])
sys.stdout.reconfigure(encoding='utf-8')
print(json.dumps(out))
"#;

const PY_DUMPS: &str = r#"
import json, sys
items = json.load(open(sys.argv[1], encoding='utf-8'))
sys.stdout.reconfigure(encoding='utf-8')
print(json.dumps([json.dumps(s) for s in items]))
"#;

fn run(exe: &str, code: &str, items: &Value) -> Vec<Value> {
    let dir = tempfile::tempdir().unwrap();
    let file = dir.path().join("in.json");
    std::fs::write(&file, serde_json::to_vec(items).unwrap()).unwrap();
    let out = common::py(exe, code, &[file.to_str().unwrap()]).expect("python run");
    serde_json::from_str(&out).expect("python output")
}

fn text_corpus() -> Vec<String> {
    let mut v: Vec<String> = Vec::new();
    // Every scalar value alone, and wrapped in the characters that change the quoting.
    for cp in 0u32..=0x10ffff {
        if let Some(c) = char::from_u32(cp) {
            v.push(c.to_string());
            if cp < 0x3000 || cp % 17 == 0 {
                v.push(format!("a{c}b"));
                v.push(format!("{c}\n{c}\r\n{c}\rx{c}"));
            }
        }
    }
    for s in [
        "",
        "'",
        "\"",
        "'\"",
        "it's",
        "say \"hi\"",
        "it's \"both\"",
        "back\\slash",
        "\t\n\r",
        "  padded\t",
        "\u{a0}x\u{a0}",
        "x\u{1c}\u{1d}\u{1e}\u{1f}y",
        "a\u{85}b\u{2028}c\u{2029}d",
        "\u{1f600} face",
        "e\u{301} combining",
        "\u{200b}zero",
        "\u{feff}bom",
        "\u{e000}private",
        "\u{ffff}",
        "\u{10ffff}",
        "line1\nline2\n",
        "line1\r\nline2\r\n\r\n",
    ] {
        v.push(s.to_string());
    }
    v
}

#[test]
fn string_builtins_match_python() {
    let Some(exe) = common::usable_python() else {
        return;
    };
    let items = text_corpus();
    let got = run(&exe, PY_TEXT, &json!(items));
    assert_eq!(got.len(), items.len());
    // The printable table is Python 3.12's (Unicode 15.0). Under a Python with a later
    // Unicode, a character assigned since is the one expected source of disagreement, and
    // only in how `repr` shows it.
    let version = common::py(
        &exe,
        "import unicodedata; print(unicodedata.unidata_version)",
        &[],
    )
    .unwrap();
    let same_unicode = version.trim() == "15.0.0";
    let (mut new_chars, mut bad) = (0, Vec::new());
    for (s, want) in items.iter().zip(&got) {
        let mine = json!([
            pytext::repr_str(s),
            pytext::strip(s),
            pytext::lstrip(s),
            pytext::splitlines(s),
            want[4]
        ]);
        if &mine == want {
            continue;
        }
        let only_repr = (1..4).all(|i| mine[i] == want[i]);
        if only_repr && !same_unicode {
            new_chars += 1;
        } else {
            bad.push(format!("{s:?}: rust {mine} python {want}"));
        }
    }
    eprintln!(
        "python Unicode {}: {new_chars} repr-only disagreements",
        version.trim()
    );
    assert!(
        bad.is_empty(),
        "{} disagreements, first few:\n{}",
        bad.len(),
        bad.iter().take(10).cloned().collect::<Vec<_>>().join("\n")
    );
}

#[test]
fn float_formatting_matches_python() {
    let Some(exe) = common::usable_python() else {
        return;
    };
    let mut bits: Vec<u64> = Vec::new();
    let mut x: u64 = 0x9e3779b97f4a7c15;
    for _ in 0..4000 {
        x ^= x << 13;
        x ^= x >> 7;
        x ^= x << 17;
        bits.push(x);
    }
    for f in [
        0.0f64,
        -0.0,
        1.0,
        0.1,
        0.5,
        0.125,
        0.375,
        0.625,
        2.5,
        1e15,
        1e16,
        1e17,
        1e-4,
        1e-5,
        123_456_789.123_456_79,
        1.5e-7,
        5e-324,
        f64::MAX,
        f64::MIN_POSITIVE,
        0.995,
        0.005,
        0.015,
        0.025,
        0.035,
        1.005,
        2.675,
        0.85,
        0.793,
        0.8598,
        0.62,
        0.786,
        1e22,
        1e23,
        9007199254740993.0,
    ] {
        bits.push(f.to_bits());
        bits.push((-f).to_bits());
    }
    for f in [f64::INFINITY, f64::NEG_INFINITY, f64::NAN] {
        bits.push(f.to_bits());
    }
    let got = run(&exe, PY_FLOAT, &json!(bits));
    for (b, want) in bits.iter().zip(&got) {
        let f = f64::from_bits(*b);
        let (r, p) = (pytext::repr_float(f), pytext::format_2f(f));
        assert_eq!(&json!([r, p]), want, "float bits {b:#x} ({f:e})");
    }
}

#[test]
fn ensure_ascii_dumps_match_python() {
    let Some(exe) = common::usable_python() else {
        return;
    };
    let items = text_corpus();
    let got = run(&exe, PY_DUMPS, &json!(items));
    for (s, want) in items.iter().zip(&got) {
        assert_eq!(&json!(pyjson::dumps_str(s)), want, "dumps of {s:?}");
    }
}

fn json_corpus() -> Vec<String> {
    let valid = [
        "{}",
        "[]",
        "null",
        "true",
        "false",
        "0",
        "-0",
        "12",
        "-12",
        "1.5",
        "-1.5e10",
        "1E+2",
        "1e-2",
        "0.5",
        "\"\"",
        "\"abc\"",
        "\"a\\nb\"",
        "\"\\u00e9\\ud83d\\ude00\"",
        "\"\\/\"",
        "[1, 2, 3]",
        "[1,[2,[3,[]]]]",
        "{\"a\": 1}",
        "{\"a\": {\"b\": [1, 2, {\"c\": null}]}}",
        "{\"a\":1,\"b\":2,\"a\":3}",
        "  {\"k\" : [ true , false , null ] }  ",
        "NaN",
        "Infinity",
        "-Infinity",
        "[NaN, Infinity, -Infinity]",
        "{\"passed\": false, \"summary\": \"x\"}",
        "{\n  \"__ds_envelope__\": 1,\n  \"generator\": \"g\",\n  \"content\": \"c\"\n}",
        "{\"moved\": [{\"from_task_id\": \"t1\"}, {\"from_task_id\": \"t2\"}]}",
        "123456789012345678901234567890",
        "1e400",
        "-1e400",
        "0e0",
        "[0.1, 0.25, 1e22]",
        "\"tab\\there\"",
        "{\"\": 1}",
        "[\"\\\\\", \"\\\"\"]",
        "\u{feff}{}",
        "{\"é\": \"ü\"}",
    ];
    let mut docs: Vec<String> = valid.iter().map(|s| s.to_string()).collect();
    let subs = [
        '{', '}', '[', ']', '"', ',', ':', '\\', 'x', '0', '-', 'e', '.', '\n', ' ', 'u', 'n', 'N',
    ];
    for d in valid {
        let chars: Vec<char> = d.chars().collect();
        for i in 0..=chars.len() {
            docs.push(chars[..i].iter().collect());
        }
        for i in 0..chars.len() {
            let mut del = chars.clone();
            del.remove(i);
            docs.push(del.iter().collect());
            for s in subs {
                let mut m = chars.clone();
                m[i] = s;
                docs.push(m.iter().collect());
            }
        }
        for s in subs {
            docs.push(format!("{d}{s}"));
            docs.push(format!("{s}{d}"));
        }
    }
    docs.extend(
        [
            "\"\\u12",
            "\"\\u12\"",
            "\"\\u12G4\"",
            "\"\\ud800\\u12\"",
            "\"\\uzzzz\"",
            "\"abc\\",
            "\"a\u{1}b\"",
            "\"a\u{1f}b\"",
            "\"a\u{20}b\"",
            "\"a\u{7f}b\"",
            "\"\\ud800\\u0041",
            "\"\\ud800\\u0041\\q\"",
            "\"\\ud800\\ud800\\udc00\"",
            "[1,]",
            "{\"a\":1,}",
            "{,}",
            "[,]",
            "{\"a\" 1}",
            "{\"a\"",
            "{\"a\":",
            "tru",
            "nul",
            "Infinit",
            "-Infinit",
            "-",
            "-a",
            "01",
            "1.",
            "1.e5",
            "1e",
            "1e+",
            ".5",
            "+1",
            "[1 2]",
            "[1,\n2,\n x]",
            "{\n\"a\":\n1\n\"b\"}",
            "\t\n\r ",
        ]
        .iter()
        .map(|s| s.to_string()),
    );
    // Deep, but under the port's nesting limit.
    docs.push(format!("{}{}", "[".repeat(800), "]".repeat(800)));
    docs.push(format!("{}1{}", "{\"a\":[".repeat(400), "]}".repeat(400)));
    docs.sort();
    docs.dedup();
    docs
}

#[test]
fn json_loads_matches_python() {
    let Some(exe) = common::usable_python() else {
        return;
    };
    let docs = json_corpus();
    let got = run(&exe, PY_JSON, &json!(docs));
    assert_eq!(got.len(), docs.len());
    let (mut ok, mut err, mut unsupported) = (0, 0, 0);
    for (doc, want) in docs.iter().zip(&got) {
        match pyjson::loads(doc) {
            Ok(v) => {
                ok += 1;
                assert_eq!(want[0], "ok", "python rejected {doc:?}: {}", want[1]);
                assert_eq!(want[1], v.py_repr(), "value of {doc:?}");
            }
            Err(LoadError::Decode(e)) => {
                err += 1;
                assert_eq!(want[0], "err", "python accepted {doc:?}: {}", want[1]);
                assert_eq!(want[1], e.to_string(), "error for {doc:?}");
            }
            Err(LoadError::Unsupported(_)) => {
                // Refused only for a lone surrogate (which a Rust string cannot hold), and
                // Python must have produced one.
                unsupported += 1;
                assert_eq!(want[0], "ok", "{doc:?}");
                let shown = want[1].as_str().unwrap();
                assert!(
                    shown.contains("\\ud8")
                        || shown.contains("\\ud9")
                        || shown.contains("\\uda")
                        || shown.contains("\\udb")
                        || shown.contains("\\udc")
                        || shown.contains("\\udd")
                        || shown.contains("\\ude")
                        || shown.contains("\\udf"),
                    "refused a document with no lone surrogate: {doc:?} -> {shown}"
                );
            }
        }
    }
    assert!(
        ok > 200 && err > 3000,
        "corpus too thin: {ok} ok, {err} errors"
    );
    // The nesting limit is the port's own (Python parses about 3,000 levels), so it is pinned
    // here rather than compared: at 900 levels a document parses, beyond that it is refused.
    let nest = |n: usize| format!("{}{}", "[".repeat(n), "]".repeat(n));
    assert!(pyjson::loads(&nest(900)).is_ok());
    assert!(pyjson::loads(&nest(901)).is_ok());
    assert!(matches!(
        pyjson::loads(&nest(902)),
        Err(LoadError::Unsupported(_))
    ));
    assert!(matches!(
        pyjson::loads(&"[".repeat(5000)),
        Err(LoadError::Unsupported(_))
    ));
    assert!(
        unsupported < ok / 2,
        "{unsupported} documents were unsupported"
    );
}
