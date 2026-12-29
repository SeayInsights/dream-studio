//! The timing claim behind the repo map's cache: a context packet over a warm cache is cheap
//! (the design target is under 50 ms), and it is cheap because unchanged files are not parsed again.
//!
//! A wall clock on a shared CI machine proves little alone, so the guard has three parts, from the
//! one that cannot flake to the one that can:
//!
//! 1. A count, not a time: with a primed cache a second pass analyses no file and reuses all of them.
//!    This is the part that fails when the cache stops working, on any machine.
//! 2. A ratio, not a number: the fastest warm packet is clearly faster than the fastest cold one,
//!    both measured on this machine in this run, taking the minimum of several runs so a noisy
//!    neighbour cannot make the warm side look slow (it can only make a sample slower, never faster
//!    than the work takes).
//! 3. A generous absolute ceiling (20 times the target) that only catches a gross regression. The
//!    target itself is enforced with `DS_PERF_STRICT=1`, for a machine where that is meaningful
//!    (a release build: `cargo test --release -p ds-native --test context_perf`).
//!
//! The measured numbers are printed (`cargo test -p ds-native --test context_perf -- --nocapture`).

mod common;

use std::fs;
use std::path::Path;
use std::time::{Duration, Instant};

use ds_native::context::{context_packet, Limits};
use ds_native::repo_map::repo_map;

const FILES: usize = 60;
const FUNCTIONS_PER_FILE: usize = 10;
const TARGET: Duration = Duration::from_millis(50);
const RUNS: usize = 7;

/// A repository of `FILES` Python files and `FILES` TypeScript files, each with
/// `FUNCTIONS_PER_FILE` functions that call each other, a function in the next file and a library
/// name, so a packet has callees, definitions and callers to find.
fn fixture(root: &Path) {
    for f in 0..FILES {
        let mut py = String::new();
        let mut ts = String::new();
        for n in 0..FUNCTIONS_PER_FILE {
            py.push_str(&format!(
                "def fn_{f}_{n}(a, b):\n    total = a + b\n    fn_{f}_{next}(a, b)\n    fn_{nf}_0(a, b)\n    os.path.join(a, b)\n    return total\n\n",
                next = (n + 1) % FUNCTIONS_PER_FILE,
                nf = (f + 1) % FILES,
            ));
            ts.push_str(&format!(
                "export function tsfn_{f}_{n}(a: number, b: number) {{\n  const total = a + b;\n  tsfn_{f}_{next}(a, b);\n  return total;\n}}\n\n",
                next = (n + 1) % FUNCTIONS_PER_FILE,
            ));
        }
        let dir = root.join(format!("pkg{}", f % 6));
        fs::create_dir_all(&dir).unwrap();
        fs::write(dir.join(format!("mod_{f}.py")), py).unwrap();
        fs::write(dir.join(format!("view_{f}.ts")), ts).unwrap();
    }
}

fn once(root: &Path, cache: &Path) -> Duration {
    let t = Instant::now();
    let p = context_packet(
        root,
        "pkg1/mod_1.py",
        "fn_1_3",
        Limits::default(),
        Some(cache),
    )
    .unwrap();
    let took = t.elapsed();
    // Keep the work observable so it cannot be optimised away, and prove the packet is the real one.
    assert_eq!(p.target.qualname, "fn_1_3");
    assert!(!p.callees.is_empty() && !p.callers.is_empty());
    took
}

fn median(v: &[Duration]) -> Duration {
    let mut s = v.to_vec();
    s.sort();
    s[s.len() / 2]
}

#[test]
fn a_warm_cache_analyses_no_file() {
    let d = tempfile::tempdir().unwrap();
    fixture(d.path());
    let cache = d.path().join("cache").join("map.json");
    let total = FILES * 2;

    let cold = repo_map(d.path(), Some(&cache)).unwrap();
    assert_eq!((cold.analysed, cold.cached), (total, 0));
    let warm = repo_map(d.path(), Some(&cache)).unwrap();
    assert_eq!(
        (warm.analysed, warm.cached),
        (0, total),
        "a second pass over an unchanged tree must come from the cache"
    );
    assert_eq!(cold.files, warm.files);
}

#[test]
fn a_context_packet_over_a_warm_cache_is_fast_and_faster_than_a_cold_one() {
    let d = tempfile::tempdir().unwrap();
    fixture(d.path());
    let root = d.path();

    // Cold: a cache that does not exist, so every file is parsed. A fresh path each time.
    let cold: Vec<Duration> = (0..RUNS)
        .map(|i| once(root, &root.join(format!("cold{i}")).join("map.json")))
        .collect();
    // Warm: one priming pass, then the timed ones read the cache and parse nothing.
    let cache = root.join("warm").join("map.json");
    once(root, &cache);
    let warm: Vec<Duration> = (0..RUNS).map(|_| once(root, &cache)).collect();

    let (cold_min, warm_min) = (*cold.iter().min().unwrap(), *warm.iter().min().unwrap());
    eprintln!(
        "context packet over {} files / {} functions: cold min {:?} median {:?}; warm min {:?} median {:?}; \
         warm is {:.1}x faster; target {:?}",
        FILES * 2,
        FILES * 2 * FUNCTIONS_PER_FILE,
        cold_min,
        median(&cold),
        warm_min,
        median(&warm),
        cold_min.as_secs_f64() / warm_min.as_secs_f64().max(1e-9),
        TARGET,
    );

    assert!(
        warm_min * 2 < cold_min,
        "a warm packet ({warm_min:?}) should be at least twice as fast as a cold one ({cold_min:?}): \
         the cache is not doing its job"
    );
    assert!(
        warm_min < TARGET * 20,
        "a warm packet took {warm_min:?}, over {:?}, twenty times the target",
        TARGET * 20
    );
    if common::hermetic::input("DS_PERF_STRICT").is_some_and(|v| v == "1") {
        assert!(
            warm_min < TARGET,
            "a warm packet took {warm_min:?}, over the {TARGET:?} target"
        );
    }
}
