//! Test only. Sees, from outside the core and with no callback into it, how many calls are
//! inside the core at one moment.
//!
//! The core's first act is to write `rc = DSK_RC_BAD_INPUT` into the verdict it was handed, and
//! its last is to write `rc = DSK_RC_OK` (on the path of a good event). `spark::validate` hands
//! it a verdict whose `rc` is `RC_NOT_RUN`, so `rc == 1` in a thread's verdict means that call
//! is between those two writes: it is inside the core. `spark::validate` publishes the address
//! of its verdict here for the length of the call (under `cfg(test)`), and a monitor thread
//! counts how many published verdicts say "inside" at once. A lock held anywhere in or around
//! `validate`, whatever its spelling, lets one call at a time past the point where `rc` is
//! written, so the count never reaches two; waiting threads still show `RC_NOT_RUN`.
//!
//! The count is of calls inside at one instant, not of calls seen one after another: each slot
//! has a generation, odd while a call is published, and a call counts only if its `rc` reads 1
//! and its generation is the same on a second read taken after every first read. Two such calls
//! were both inside during the instant between the two passes, however fast a lock hands over.
use super::{validate, Taxonomy};
use crate::model::{Entry, EventIn, Value, Verdict};
use std::ptr;
use std::sync::atomic::{AtomicBool, AtomicI32, AtomicPtr, AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

const SLOTS: usize = 256;
static NEXT_SLOT: AtomicUsize = AtomicUsize::new(0);
static IN_FLIGHT: [AtomicPtr<i32>; SLOTS] = [const { AtomicPtr::new(ptr::null_mut()) }; SLOTS];
static GENERATION: [AtomicUsize; SLOTS] = [const { AtomicUsize::new(0) }; SLOTS];

thread_local! {
    static SLOT: usize = {
        let n = NEXT_SLOT.fetch_add(1, Ordering::SeqCst);
        assert!(n < SLOTS, "more threads called validate than the probe has slots");
        n
    };
}

/// Publish the address of a verdict's `rc` for the length of one call; returns the slot.
pub(super) fn publish(rc: *mut i32) -> usize {
    let slot = SLOT.with(|s| *s);
    IN_FLIGHT[slot].store(rc, Ordering::SeqCst);
    GENERATION[slot].fetch_add(1, Ordering::SeqCst); // odd: published
    slot
}

pub(super) fn retire(slot: usize) {
    GENERATION[slot].fetch_add(1, Ordering::SeqCst); // even: retired
    IN_FLIGHT[slot].store(ptr::null_mut(), Ordering::SeqCst);
}

/// Is the verdict at `p` saying its call is inside the core? (The core writes it without
/// synchronisation, which is the point: this reads what it wrote. A retired caller's stack is
/// still mapped while the workers are alive, so a stale address reads a stale value, and the
/// generation check below discards it.)
fn inside(p: *mut i32) -> bool {
    // SAFETY: `p` is the `rc` of a verdict on a worker's stack, aligned, and the worker outlives
    // the monitor.
    !p.is_null() && unsafe { AtomicI32::from_ptr(p) }.load(Ordering::SeqCst) == 1
}

/// How many calls were inside the core at one and the same instant.
fn inside_together() -> usize {
    let used = NEXT_SLOT.load(Ordering::SeqCst).min(SLOTS);
    let mut first = Vec::new();
    for slot in 0..used {
        let generation = GENERATION[slot].load(Ordering::SeqCst);
        let p = IN_FLIGHT[slot].load(Ordering::SeqCst);
        if generation % 2 == 1 && inside(p) {
            first.push((slot, generation, p));
        }
    }
    // Every first read is over. A call that is still inside, with the same generation, was inside
    // throughout, so all that pass here were inside together at the end of the first pass.
    first
        .into_iter()
        .filter(|&(slot, generation, p)| {
            inside(p) && GENERATION[slot].load(Ordering::SeqCst) == generation
        })
        .count()
}

/// A good event, with `extra` top-level entries added.
pub(super) fn good_event(extra: Vec<Entry>) -> EventIn {
    let s = |k: &str, v: &str| Entry {
        key: k.into(),
        value: Value::Str(v.into()),
    };
    let object = |k: &str| Entry {
        key: k.into(),
        value: Value::Object { nonempty: true },
    };
    let mut top = vec![
        s("event_id", "123e4567-e89b-12d3-a456-426614174000"),
        s("event_type", "agent.execution.completed"),
        s("timestamp", "2026-02-01T10:00:00Z"),
        object("trace"),
        s("severity", "info"),
        object("payload"),
    ];
    top.extend(extra);
    EventIn {
        top,
        trace: vec![s("project_id", "p1")],
        actor: vec![],
        overflow: false,
    }
}

pub(super) fn taxonomy() -> Taxonomy {
    Taxonomy::new(&[b"agent.execution.completed".to_vec()])
}

/// Eight threads call `validate` in a loop while this thread watches. Two calls must be seen
/// inside the core together, on any number of cores: a time-sliced thread stays inside the core
/// while it is descheduled, so even one core shows it unless something serialises the calls.
#[test]
fn calls_run_inside_the_core_at_the_same_moment() {
    let tax = Arc::new(taxonomy());
    let stop = Arc::new(AtomicBool::new(false));
    let workers: Vec<_> = (0..8)
        .map(|_| {
            let (tax, stop) = (tax.clone(), stop.clone());
            std::thread::spawn(move || {
                let e = good_event(vec![]);
                while !stop.load(Ordering::Relaxed) {
                    assert_eq!(validate(&e, &tax).unwrap(), Verdict::Accepted);
                }
            })
        })
        .collect();

    let mut most = 0;
    let deadline = Instant::now() + Duration::from_secs(5);
    while most < 2 && Instant::now() < deadline {
        most = most.max(inside_together());
    }
    let together = most >= 2;
    stop.store(true, Ordering::Relaxed);
    for w in workers {
        w.join().unwrap();
    }
    println!("overlap witness: most calls seen inside the core at once: {most}");
    if most == 0 {
        // The core never showed its first write: this build keeps `rc` out of memory until the
        // end. The check cannot say anything here; say so rather than pass silently.
        eprintln!("overlap witness UNOBSERVABLE: no call was ever seen inside the core");
        return;
    }
    assert!(
        together,
        "no two calls were ever inside the core together (most seen: {most}): the calls are \
         serialised, is a lock held in or around validate?"
    );
}
