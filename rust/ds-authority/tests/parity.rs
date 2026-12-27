//! Parity between `WorkOrderProjection` (Python) and this crate.
//!
//! The same canonical events, with the same clock, go through both into two databases
//! bootstrapped at the head schema; every row of `business_work_orders` and
//! `work_order_dependencies` is compared column by column and by storage class, and so is
//! each event's return value. The transition table is compared for every pair of statuses,
//! sentence included. Skipped, with a message, when no Python 3.11+ that can import `core`
//! is found; set `DS_PYTHON` to choose one.

use std::path::{Path, PathBuf};
use std::process::Command;

use ds_authority::lifecycle::{transition_refusal, WORK_ORDER_TRANSITIONS};
use ds_authority::{apply_event_at, AuthorityError};
use rusqlite::types::ValueRef;
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Value};

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .expect("repo root")
}

fn python() -> Option<String> {
    let candidates = std::env::var("DS_PYTHON")
        .ok()
        .into_iter()
        .chain(["python3", "python", "py"].map(String::from));
    candidates.into_iter().find(|exe| {
        Command::new(exe)
            .args([
                "-c",
                "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)",
            ])
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false)
    })
}

fn py(exe: &str, code: &str, args: &[&str]) -> Result<String, String> {
    let out = Command::new(exe)
        .current_dir(repo_root())
        .env("PYTHONPATH", repo_root())
        .env("DREAM_STUDIO_CREATE_AUTHORITY", "1")
        .env("PYTHONIOENCODING", "utf-8")
        .args(["-c", code])
        .args(args)
        .output()
        .map_err(|e| e.to_string())?;
    if !out.status.success() {
        return Err(String::from_utf8_lossy(&out.stderr).into_owned());
    }
    Ok(String::from_utf8_lossy(&out.stdout).into_owned())
}

fn usable_python() -> Option<String> {
    let Some(exe) = python() else {
        eprintln!("skipped: no Python >= 3.11 on PATH (set DS_PYTHON)");
        return None;
    };
    match py(
        &exe,
        "import core.projections.work_order_projection, core.work_orders.task_status",
        &[],
    ) {
        Ok(_) => Some(exe),
        Err(e) if e.contains("ModuleNotFoundError") => {
            eprintln!("skipped: {exe} cannot import the dream-studio packages: {e}");
            None
        }
        Err(e) => panic!("python import failed: {e}"),
    }
}

const BOOTSTRAP: &str = "import sys; from pathlib import Path; \
    from core.config.sqlite_bootstrap import bootstrap_database; \
    bootstrap_database(Path(sys.argv[1]))";

/// Runs the Python projection over the events with a clock the test controls: event `i`
/// is handled at `clock(i)`. Prints each event's return value as JSON.
const PY_REPLAY: &str = r#"
import datetime as d, json, sqlite3, sys
import core.projections.work_order_projection as wop
CURRENT = [None]
class FakeDT(d.datetime):
    @classmethod
    def now(cls, tz=None):
        return d.datetime.fromisoformat(CURRENT[0])
wop.datetime = FakeDT
events = json.load(open(sys.argv[1], encoding='utf-8'))
conn = sqlite3.connect(sys.argv[2])
proj = wop.WorkOrderProjection()
out = []
for i, e in enumerate(events):
    CURRENT[0] = json.loads(sys.argv[3])[i]
    try:
        out.append(proj.handle(e, conn))
    except Exception as exc:
        out.append("error:" + type(exc).__name__)
conn.commit()
print(json.dumps(out))
"#;

const PY_REFUSALS: &str = r#"
import json, sys
from core.work_orders.task_status import transition_refusal, WORK_ORDER_TRANSITIONS
names = json.loads(sys.argv[1])
out = {f"{c}>{t}": transition_refusal("W", c, t) for c in names for t in names}
out["None>created"] = transition_refusal("W", None, "created")
out["transitions"] = {k: list(v) for k, v in WORK_ORDER_TRANSITIONS.items()}
print(json.dumps(out))
"#;

fn clock(i: usize) -> String {
    format!("2030-01-01T00:{:02}:{:02}+00:00", i / 60, i % 60)
}

fn ev(id: &str, ty: &str, ts: &str, wo: Option<&str>, payload: Value) -> Value {
    let mut e =
        json!({"event_id": id, "event_type": ty, "event_timestamp": ts, "payload": payload});
    if let Some(w) = wo {
        e["work_order_id"] = json!(w);
        e["project_id"] = json!("p1");
        e["milestone_id"] = json!("m1");
    }
    e
}

fn events() -> Vec<Value> {
    let t = |n: u32| format!("2026-02-01T10:00:{n:02}Z");
    vec![
        // A full life, with a bad priority that must degrade to the default.
        ev(
            "a1",
            "work_order.created",
            &t(1),
            Some("w1"),
            json!({"title": "T", "type": "infrastructure", "description": "d", "priority": "urgent", "originating_symptom": "sym"}),
        ),
        ev("a2", "work_order.started", &t(2), Some("w1"), json!({})),
        ev(
            "a3",
            "work_order.review_requested",
            &t(3),
            Some("w1"),
            json!({}),
        ),
        ev("a4", "work_order.pushed", &t(4), Some("w1"), json!({})),
        ev("a5", "work_order.ci_failed", &t(5), Some("w1"), json!({})),
        ev("a6", "work_order.closed", &t(6), Some("w1"), json!({})),
        ev("a7", "work_order.reopened", &t(7), Some("w1"), json!({})),
        // A duplicate event id is skipped; a duplicate created is a no-op.
        ev("a7", "work_order.started", &t(8), Some("w1"), json!({})),
        ev(
            "a9",
            "work_order.created",
            &t(9),
            Some("w1"),
            json!({"title": "Other", "priority": "defect"}),
        ),
        // Out of order: closed arrives before created, then created backfills.
        ev("b1", "work_order.closed", &t(10), Some("w2"), json!({})),
        ev(
            "b2",
            "work_order.created",
            &t(11),
            Some("w2"),
            json!({"title": "Late", "type": "documentation", "description": "kept off", "priority": "backlog"}),
        ),
        // Block and unblock: the payload phase wins, else the recorded phase, else in_progress.
        ev(
            "c1",
            "work_order.created",
            &t(12),
            Some("w3"),
            json!({"title": "B", "priority": "blocker"}),
        ),
        ev("c2", "work_order.started", &t(13), Some("w3"), json!({})),
        ev(
            "c3",
            "work_order.blocked",
            &t(14),
            Some("w3"),
            json!({"reason": "waiting", "from_status": " in_progress "}),
        ),
        ev("c4", "work_order.unblocked", &t(15), Some("w3"), json!({})),
        ev(
            "c5",
            "work_order.blocked",
            &t(16),
            Some("w3"),
            json!({"block_reason": "x", "from_status": "in_review"}),
        ),
        ev(
            "c6",
            "work_order.unblocked",
            &t(17),
            Some("w3"),
            json!({"to_status": "pushed"}),
        ),
        ev(
            "c7",
            "work_order.blocked",
            &t(18),
            Some("w3"),
            json!({"from_status": "closed"}),
        ),
        ev(
            "c8",
            "work_order.unblocked",
            &t(19),
            Some("w3"),
            json!({"to_status": "nonsense"}),
        ),
        ev(
            "c9",
            "work_order.blocked",
            &t(20),
            Some("w3"),
            json!({"reason": "", "block_reason": ""}),
        ),
        // Cancel, delete.
        ev("d1", "work_order.created", &t(21), Some("w4"), json!({})),
        ev("d2", "work_order.cancelled", &t(22), Some("w4"), json!({})),
        ev("d3", "work_order.created", &t(23), Some("w5"), json!({})),
        ev("d4", "work_order.deleted", &t(24), Some("w5"), json!({})),
        // Reorder: valid, boolean, string, float.
        ev(
            "e1",
            "work_order.reordered",
            &t(25),
            Some("w3"),
            json!({"sequence_order": 7}),
        ),
        ev(
            "e2",
            "work_order.reordered",
            &t(26),
            Some("w3"),
            json!({"sequence_order": true}),
        ),
        ev(
            "e3",
            "work_order.reordered",
            &t(27),
            Some("w3"),
            json!({"sequence_order": "9"}),
        ),
        ev(
            "e4",
            "work_order.reordered",
            &t(28),
            Some("w3"),
            json!({"sequence_order": 2.0}),
        ),
        // Dependencies: add (creates a skeleton for the target), add again, remove, malformed.
        ev(
            "f1",
            "work_order.dependency_added",
            &t(29),
            Some("w1"),
            json!({"depends_on_id": "w9"}),
        ),
        ev(
            "f2",
            "work_order.dependency_added",
            &t(30),
            Some("w1"),
            json!({"depends_on_id": "w9"}),
        ),
        ev(
            "f3",
            "work_order.dependency_added",
            &t(31),
            Some("w1"),
            json!({"depends_on_id": "w2"}),
        ),
        ev(
            "f4",
            "work_order.dependency_removed",
            &t(32),
            Some("w1"),
            json!({"depends_on_id": "w2"}),
        ),
        ev(
            "f5",
            "work_order.dependency_added",
            &t(33),
            Some("w1"),
            json!({}),
        ),
        ev(
            "f6",
            "work_order.dependency_added",
            &t(34),
            Some("w1"),
            json!({"depends_on_id": ""}),
        ),
        // No work-order id anywhere: skipped. The payload id is the fallback; so is a falsy event id.
        ev("g1", "work_order.started", &t(35), None, json!({})),
        ev(
            "g2",
            "work_order.created",
            &t(36),
            None,
            json!({"work_order_id": "w6", "project_id": "pp", "title": "FromPayload"}),
        ),
        json!({"event_id": "g3", "event_type": "work_order.started", "event_timestamp": t(37), "work_order_id": "", "payload": {"work_order_id": "w6"}}),
        // A payload that is absent or null, a type the projection does not consume, numeric columns.
        json!({"event_id": "h1", "event_type": "work_order.created", "event_timestamp": t(38), "work_order_id": "w7", "payload": null}),
        json!({"event_id": "h2", "event_type": "work_order.created", "event_timestamp": t(39), "work_order_id": "w8"}),
        ev(
            "h3",
            "work_order.something_else",
            &t(40),
            Some("w10"),
            json!({}),
        ),
        ev(
            "h4",
            "work_order.created",
            &t(41),
            Some("w11"),
            json!({"title": 12, "description": 3.5, "type": true}),
        ),
        // An unblock with no payload, as the LAST event of its work order, so nothing
        // overwrites what it set: it returns to the phase recorded at block time and clears
        // the reason.
        ev("i1", "work_order.created", &t(43), Some("w13"), json!({})),
        ev(
            "i2",
            "work_order.blocked",
            &t(44),
            Some("w13"),
            json!({"reason": "r", "from_status": "in_review"}),
        ),
        ev("i3", "work_order.unblocked", &t(45), Some("w13"), json!({})),
        // Unicode survives.
        ev(
            "h5",
            "work_order.created",
            &t(42),
            Some("w12"),
            json!({"title": "café 😀 日本"}),
        ),
    ]
}

fn dump(db: &Path, table: &str, order: &str) -> Vec<Vec<String>> {
    let conn = Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY).unwrap();
    let mut stmt = conn
        .prepare(&format!("SELECT * FROM {table} ORDER BY {order}"))
        .unwrap();
    let names: Vec<String> = stmt.column_names().iter().map(|s| s.to_string()).collect();
    let mut rows = stmt.query([]).unwrap();
    let mut out = Vec::new();
    while let Some(row) = rows.next().unwrap() {
        out.push(
            names
                .iter()
                .enumerate()
                .map(|(i, n)| {
                    let cell = match row.get_ref(i).unwrap() {
                        ValueRef::Null => "null".to_string(),
                        ValueRef::Integer(v) => format!("int:{v}"),
                        ValueRef::Real(f) => format!("real:{f}"),
                        ValueRef::Text(t) => format!("text:{}", String::from_utf8_lossy(t)),
                        ValueRef::Blob(_) => "blob".to_string(),
                    };
                    format!("{n}={cell}")
                })
                .collect(),
        );
    }
    out
}

#[test]
fn projection_matches_python() {
    let Some(exe) = usable_python() else { return };
    let dir = tempfile::tempdir().unwrap();
    let py_db = dir.path().join("py.db");
    let rs_db = dir.path().join("rs.db");
    py(&exe, BOOTSTRAP, &[py_db.to_str().unwrap()]).unwrap();
    py(&exe, BOOTSTRAP, &[rs_db.to_str().unwrap()]).unwrap();

    let evs = events();
    let events_json = dir.path().join("events.json");
    std::fs::write(&events_json, serde_json::to_vec(&evs).unwrap()).unwrap();
    let clocks: Vec<String> = (0..evs.len()).map(clock).collect();
    let py_ret: Vec<Value> = serde_json::from_str(
        &py(
            &exe,
            PY_REPLAY,
            &[
                events_json.to_str().unwrap(),
                py_db.to_str().unwrap(),
                &serde_json::to_string(&clocks).unwrap(),
            ],
        )
        .unwrap(),
    )
    .unwrap();

    let conn = Connection::open(&rs_db).unwrap();
    let rs_ret: Vec<Value> = evs
        .iter()
        .enumerate()
        .map(|(i, e)| match apply_event_at(&conn, e, &clocks[i]) {
            Ok(n) => json!(n),
            Err(AuthorityError::Sqlite(_)) => json!("error:IntegrityError"),
            Err(other) => panic!("event {} unexpectedly refused: {other}", e["event_id"]),
        })
        .collect();
    drop(conn);

    assert_eq!(rs_ret, py_ret, "per-event return values differ");
    assert_eq!(
        dump(&rs_db, "business_work_orders", "work_order_id"),
        dump(&py_db, "business_work_orders", "work_order_id"),
        "business_work_orders differs"
    );
    assert_eq!(
        dump(
            &rs_db,
            "work_order_dependencies",
            "work_order_id, depends_on_id"
        ),
        dump(
            &py_db,
            "work_order_dependencies",
            "work_order_id, depends_on_id"
        ),
        "work_order_dependencies differs"
    );
    // The scenario must actually exercise the machine.
    let rows = dump(&py_db, "business_work_orders", "work_order_id");
    assert!(
        rows.len() >= 10,
        "scenario produced only {} rows",
        rows.len()
    );
}

#[test]
fn transition_table_and_refusals_match_python() {
    let Some(exe) = usable_python() else { return };
    let names: Vec<&str> = [
        "created",
        "in_progress",
        "in_review",
        "pushed",
        "ci_issues",
        "closed",
        "blocked",
        "cancelled",
        "deleted",
        "weird",
    ]
    .to_vec();
    let py_out: Value = serde_json::from_str(
        &py(
            &exe,
            PY_REFUSALS,
            &[&serde_json::to_string(&names).unwrap()],
        )
        .unwrap(),
    )
    .unwrap();

    for c in &names {
        for t in &names {
            let want = &py_out[format!("{c}>{t}")];
            let got = transition_refusal("W", Some(c), t);
            assert_eq!(
                got.as_deref(),
                want.as_str(),
                "refusal differs for {c} -> {t}"
            );
        }
    }
    assert_eq!(
        transition_refusal("W", None, "created").as_deref(),
        py_out["None>created"].as_str()
    );
    for (status, moves) in WORK_ORDER_TRANSITIONS {
        let want: Vec<&str> = py_out["transitions"][status]
            .as_array()
            .unwrap_or_else(|| panic!("python has no row for {status}"))
            .iter()
            .map(|v| v.as_str().unwrap())
            .collect();
        assert_eq!(*moves, want.as_slice(), "moves from {status}");
    }
    assert_eq!(
        py_out["transitions"].as_object().unwrap().len(),
        WORK_ORDER_TRANSITIONS.len()
    );
}
