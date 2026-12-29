//! The two numeric steps of `ds usage record` against Python, on their own: the quote
//! (`quote_cost`, every model in the price table) and `round(x, 6)`.
//!
//! `telemetry_parity` runs whole commands, which reach a handful of models and two exact ties.
//! These tests reach what a handful cannot: every priced model, and the doubles on which a
//! half-even round of the exact binary value and the nearby shortcuts disagree. The answers are
//! recorded from `core.pricing.claude_models` into `tests/golden/` by `rust/tools/regen-golden.sh`;
//! in `DS_GOLDEN=check` mode the same call re-runs Python, so a model price changed on one side
//! only (the Python table, or the copy the port reads) fails there.

use ds_doors::usage::{quote_cost, round6};
use ds_golden::{golden, when_checking};
use serde_json::{json, Value};

const REFERENCE: &str = "rust/ds-doors/tools/quote_reference.py";

/// `pricing.json` is generated from `CLAUDE_MODEL_PRICING` and is what the port prices with; it is
/// not a recorded answer. `DS_GOLDEN=check` regenerates it from the live Python and requires the
/// checked-in file to match; `rust/tools/regen-golden.sh` rewrites it in `record` mode.
#[test]
fn pricing_json_matches_the_python_table() {
    let checked_in = include_str!("../pricing.json").replace("\r\n", "\n");
    let table: Value = serde_json::from_str(&checked_in).expect("pricing.json is JSON");
    for (model, rates) in table.as_object().expect("pricing.json is an object") {
        for key in ["input", "output", "cache_write", "cache_read"] {
            assert!(rates[key].as_f64().is_some(), "{model} has no {key} rate");
        }
    }
    when_checking(|py| {
        let fresh = py
            .script("rust/ds-doors/tools/gen_pricing.py", &["--stdout"])
            .replace("\r\n", "\n");
        assert_eq!(
            checked_in, fresh,
            "pricing.json is stale: run `rust/tools/regen-golden.sh`"
        );
    });
}

/// Run the reference script on `inputs` (written to a temporary file; argv is too short for them).
fn reference(py: &ds_golden::Python, kind: &str, inputs: &Value) -> Value {
    let dir = tempfile::tempdir().unwrap();
    let file = dir.path().join("inputs.json");
    std::fs::write(&file, inputs.to_string()).unwrap();
    let printed = py.script(REFERENCE, &[kind, file.to_str().unwrap()]);
    serde_json::from_str(&printed)
        .unwrap_or_else(|e| panic!("reference output: {e}: {printed:.200}"))
}

/// The next double up or down.
fn next_up(x: f64) -> f64 {
    f64::from_bits(if x >= 0.0 {
        x.to_bits() + 1
    } else {
        x.to_bits() - 1
    })
}

fn next_down(x: f64) -> f64 {
    f64::from_bits(if x > 0.0 {
        x.to_bits() - 1
    } else {
        x.to_bits() + 1
    })
}

/// A fixed xorshift stream: the same doubles on every run, so the digest of the inputs holds.
struct Rng(u64);

impl Rng {
    fn next(&mut self) -> u64 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        self.0
    }
}

fn rounding_inputs() -> Vec<f64> {
    let mut xs: Vec<f64> = vec![
        // The ties named in review: 5e-7 and 2.5e-6 are not exact in binary, 0.1234565 neither.
        0.0000005,
        5e-7,
        2.5e-6,
        1.5e-6,
        3.5e-6,
        4.5e-7,
        5.5e-7,
        0.1234565,
        0.1234575,
        // Exact ties (dyadic): the half-even rule picks the even digit.
        0.0078125,
        0.0234375,
        0.5,
        2.5,
        0.015625,
        0.046875,
        0.0,
        1e-6,
        1e-7,
        3e-5,
        3e-6,
        0.9999995,
        12345.6789015,
    ];
    // Every multiple of half a millionth up to 0.0002, and the doubles either side of each.
    for k in 0..400u32 {
        xs.push(f64::from(k) * 0.5 / 1e6);
    }
    // Dyadic rationals with seven decimal places: true ties.
    for k in 0..2000u32 {
        xs.push(f64::from(k) / 128.0 / 1000.0);
    }
    let around: Vec<f64> = xs
        .iter()
        .flat_map(|&x| [next_up(x), next_down(x)])
        .collect();
    xs.extend(around);
    // What a cost really is: tokens times a per-million rate, over a million.
    let mut rng = Rng(0x9e37_79b9_7f4a_7c15);
    let rates = [3.0, 15.0, 0.3, 1.25, 2.5, 18.75, 0.08, 0.1, 5.0, 0.5];
    for _ in 0..800 {
        let tokens = (rng.next() % 4_000_000_000) as f64;
        let rate = rates[(rng.next() % rates.len() as u64) as usize];
        xs.push(tokens * rate / 1_000_000.0);
    }
    for _ in 0..400 {
        // Small enough that round(x, 6) lands on the 6th place.
        xs.push((rng.next() % 2_000_000_000) as f64 / 1e9 / 1e3);
        xs.push((rng.next() >> 11) as f64 / (1u64 << 53) as f64);
    }
    xs
}

#[test]
fn round6_is_python_round_to_six_places() {
    let xs = rounding_inputs();
    let bits: Vec<String> = xs.iter().map(|x| x.to_bits().to_string()).collect();
    let inputs = json!({ "bits": bits });
    let want = golden(env!("CARGO_MANIFEST_DIR"), "quote_round6", &inputs, |py| {
        reference(py, "round", &inputs)
    });
    let want: Vec<f64> = want["rounded"]
        .as_str()
        .unwrap()
        .split(',')
        .map(|s| s.parse().unwrap())
        .collect();
    assert_eq!(want.len(), xs.len());
    let wrong: Vec<String> = xs
        .iter()
        .zip(&want)
        .filter(|(x, w)| round6(**x).to_bits() != w.to_bits())
        .take(8)
        .map(|(x, w)| format!("round6({x:e}) = {:e}, Python says {w:e}", round6(*x)))
        .collect();
    assert!(wrong.is_empty(), "{}", wrong.join("\n"));
    // The inputs have to include the cases this exists for: values the shortcut
    // `(x * 1e6).round() / 1e6` rounds differently from Python.
    let shortcut = |x: f64| (x * 1e6).round() / 1e6;
    let split = xs
        .iter()
        .zip(&want)
        .filter(|(x, w)| shortcut(**x).to_bits() != w.to_bits())
        .count();
    assert!(
        split >= 50,
        "only {split} inputs tell the shortcut from Python"
    );
}

/// Every model in the price table the port reads, in the spellings `_normalize_model_id`
/// accepts, with count sets that exercise each rate alone and all four together.
fn quote_inputs() -> Value {
    let pricing: Value =
        serde_json::from_str(include_str!("../pricing.json")).expect("pricing.json is JSON");
    let models: Vec<String> = pricing.as_object().unwrap().keys().cloned().collect();
    assert!(models.len() >= 10, "the price table is read: {models:?}");
    let counts: [[i64; 4]; 8] = [
        [1, 0, 0, 0],
        [0, 1, 0, 0],
        [0, 0, 1, 0],
        [0, 0, 0, 1],
        [123_456, 7_890, 4_321, 987_654],
        [999_999_999_999, 300_000_000_000, 5, 7],
        [10, 10, 10, 10],
        [0, 0, 0, 0],
    ];
    let mut spellings: Vec<String> = Vec::new();
    for m in &models {
        spellings.push(m.clone());
        spellings.push(format!("{m}-20250101"));
        spellings.push(format!("  {}  ", m.to_uppercase()));
    }
    // No rate: unpriced, not zero.
    for m in [
        "claude-nonesuch-9",
        "",
        "unknown",
        "unspecified",
        "gpt-5",
        "claude-sonnet-4-6-2025",
    ] {
        spellings.push(m.to_string());
    }
    let turns: Vec<Value> = spellings
        .iter()
        .flat_map(|m| counts.iter().map(move |c| json!([m, c])))
        .collect();
    json!({ "turns": turns })
}

#[test]
fn quote_cost_prices_every_model_like_python() {
    let inputs = quote_inputs();
    let want = golden(env!("CARGO_MANIFEST_DIR"), "quote_models", &inputs, |py| {
        reference(py, "quote", &inputs)
    });
    let want = want["quotes"].as_array().unwrap();
    let turns = inputs["turns"].as_array().unwrap();
    assert_eq!(want.len(), turns.len());
    let mut priced = 0;
    for (turn, w) in turns.iter().zip(want) {
        let model = turn[0].as_str().unwrap();
        let c: Vec<i64> = turn[1]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_i64().unwrap())
            .collect();
        let (cost, status) = quote_cost(model, [c[0], c[1], c[2], c[3]]);
        assert_eq!(status, w[1].as_str().unwrap(), "{model:?} {c:?}: status");
        match (cost, w[0].as_str()) {
            (None, None) => {}
            (Some(got), Some(want)) => {
                let want: f64 = want.parse().unwrap();
                assert_eq!(
                    got.to_bits(),
                    want.to_bits(),
                    "{model:?} {c:?}: {got:e} vs {want:e}"
                );
                priced += 1;
            }
            (got, want) => panic!("{model:?} {c:?}: Rust {got:?}, Python {want:?}"),
        }
    }
    assert!(priced > turns.len() / 2, "most of the turns are priced");
}
