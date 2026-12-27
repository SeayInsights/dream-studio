//! Parity between the Python spool (`spool.writer`, `spool.ingestor`) and this crate.
//!
//! The same files go into two spool roots; Python ingests one and Rust the other, into two
//! databases; the resulting directory trees (names, bytes, failure reasons) and the rows of
//! the raw and dual-canonical tables are compared. The writer is compared byte for byte.
//! Skipped, with a message, when no Python 3.11+ that can import `core` is found; set
//! `DS_PYTHON` to choose one.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::process::Command;

use ds_events::routes::{registered, Routes};
use ds_spool::{ingest_pending, write_event};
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
    match py(&exe, "import spool.ingestor, spool.writer", &[]) {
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

const PY_INGEST: &str = r#"
import json, sys
from pathlib import Path
from spool.ingestor import ingest_pending
r = ingest_pending(root=Path(sys.argv[1]), db_path=Path(sys.argv[2]))
print(json.dumps({"processed": r.processed, "failed": r.failed, "skipped": r.skipped, "lock_error": r.lock_error}))
"#;

const PY_WRITE: &str = r#"
import json, sys
from pathlib import Path
from spool.writer import write_event
out = []
for e in json.load(open(sys.argv[1], encoding='utf-8')):
    try:
        write_event(e, Path(sys.argv[2]))
        out.append("ok")
    except Exception as exc:
        out.append(f"{type(exc).__name__}: {exc}")
print(json.dumps(out))
"#;

fn route_class(want: Routes) -> String {
    let mut names: Vec<&str> = registered()
        .filter(|(_, r)| *r == want)
        .map(|(n, _)| n)
        .collect();
    names.sort_unstable();
    names
        .first()
        .unwrap_or_else(|| panic!("no event type routes to {want:?}"))
        .to_string()
}

fn ts(n: u32) -> String {
    format!("2026-02-01T10:00:{n:02}Z")
}

fn envelope(id: &str, event_type: &str, n: u32) -> Value {
    json!({"event_id": id, "event_type": event_type, "timestamp": ts(n), "schema_version": 1,
           "trace": {"session_id": "s1", "project_id": "p1"}, "payload": {"k": "v"}})
}

/// (file name, bytes) of the spool inbox.
fn inbox() -> Vec<(String, Vec<u8>)> {
    let business = route_class(Routes {
        business: true,
        ai: false,
    });
    let ai = route_class(Routes {
        business: false,
        ai: true,
    });
    let both = route_class(Routes {
        business: true,
        ai: true,
    });
    let raw = route_class(Routes {
        business: false,
        ai: false,
    });
    let j = |v: Value| serde_json::to_vec(&v).unwrap();
    let mut bom = vec![0xEF, 0xBB, 0xBF];
    bom.extend(j(envelope("bom", &business, 30)));
    vec![
        (
            "01-business.json".into(),
            j(envelope("e-business", &business, 1)),
        ),
        ("02-ai.json".into(), j(envelope("e-ai", &ai, 2))),
        ("03-both.json".into(), {
            let mut e = envelope("e-both", &both, 3);
            e["schema_version"] = json!(2);
            e["severity"] = json!("warn");
            j(e)
        }),
        ("04-raw.json".into(), j(envelope("e-raw", &raw, 4))),
        (
            "05-unregistered.json".into(),
            j(envelope("e-unreg", "zz.not.registered", 5)),
        ),
        // The same event id again: INSERT OR IGNORE, and still counted as processed.
        (
            "06-dup.json".into(),
            j(envelope("e-business", &business, 6)),
        ),
        (
            "07-missing.json".into(),
            j(json!({"event_id": "e-missing", "event_type": business})),
        ),
        ("08-badjson.json".into(), b"{not json".to_vec()),
        ("09-list.json".into(), b"[1, 2]".to_vec()),
        ("10-str.json".into(), b"\"hi\"".to_vec()),
        ("11-skill-ok.json".into(), {
            let mut e = envelope("e-skill-ok", "skill.invoked", 11);
            e["trace"] = json!({"skill_id": "ds-scan"});
            j(e)
        }),
        ("12-skill-bad.json".into(), {
            let mut e = envelope("e-skill-bad", "skill.invoked", 12);
            e["trace"] = json!({"skill_id": "bogus"});
            j(e)
        }),
        ("13-skill-top.json".into(), {
            let mut e = envelope("e-skill-top", "skill.invoked", 13);
            e["skill_id"] = json!("ds-x\n");
            j(e)
        }),
        (
            "14-skill-none.json".into(),
            j(envelope("e-skill-none", "skill.invoked", 14)),
        ),
        ("15-skill-trace-str.json".into(), {
            let mut e = envelope("e-skill-ts", "skill.invoked", 15);
            e["trace"] = json!("text");
            j(e)
        }),
        ("16-null-type.json".into(), {
            let mut e = envelope("e-nulltype", &business, 16);
            e["event_type"] = json!(null);
            j(e)
        }),
        ("17-int-id.json".into(), {
            let mut e = envelope("x", &both, 17);
            e["event_id"] = json!(5);
            j(e)
        }),
        ("18-unicode.json".into(), {
            let mut e = envelope("e-unicode", &both, 18);
            e["payload"] = json!({"note": "café 😀 日本"});
            j(e)
        }),
        ("19-empty.json".into(), Vec::new()),
        ("20-bom.json".into(), bom),
        ("21-null-version.json".into(), {
            let mut e = envelope("e-nullver", &business, 21);
            e["schema_version"] = json!(null);
            j(e)
        }),
        (
            "22-UPPER.JSON".into(),
            j(envelope("e-upper", &business, 22)),
        ),
        ("23-not-an-event.txt".into(), b"ignored".to_vec()),
        ("24-partial.json.tmp".into(), b"{\"event_id\":".to_vec()),
        // Execution events: projected into `execution_events` after the canonical write.
        ("25-exec-started.json".into(), {
            let mut e = envelope("x-started", "execution.started", 25);
            e["trace"] = json!({"session_id": "s1", "project_id": "p1", "milestone_id": "m1",
                "task_id": "t1", "process_run_id": "r1", "actor_type": "agent",
                "actor_id": "a1", "agent_id": "ag1", "skill_id": "ds-scan",
                "workflow_id": "w1", "hook_id": "h1", "tool_id": "tl1",
                "model_id": "mo1", "adapter_id": "ad1"});
            e["payload"] = json!({"event_name": "build.started", "source_refs": ["a", "b\u{e9}"],
                "evidence_refs": [{"k": 1}], "outcome_status": "ok",
                "note": "caf\u{e9} \u{1F600}", "nested": {"z": [1, 2.5, null, true]}});
            j(e)
        }),
        (
            "26-exec-completed.json".into(),
            j(envelope("x-completed", "execution.completed", 26)),
        ),
        ("27-exec-falsy.json".into(), {
            let mut e = envelope("x-falsy", "execution.failed", 27);
            e["trace"] = json!({"project_id": 5, "task_id": 2.5, "agent_id": false});
            e["payload"] = json!({"event_name": "", "source_refs": "", "evidence_refs": {"a": 1},
                "outcome_status": 0, "extra": 0});
            j(e)
        }),
        // The same event id again: the raw insert is ignored and the projection is a no-op.
        (
            "28-exec-dup.json".into(),
            j(envelope("x-started", "execution.started", 28)),
        ),
        ("30-exec-payload-list.json".into(), {
            let mut e = envelope("x-payload-list", "execution.started", 30);
            e["payload"] = json!([1, 2]);
            j(e)
        }),
        ("31-exec-null-payload.json".into(), {
            let mut e = envelope("x-null-payload", "execution.completed", 31);
            e["payload"] = json!(null);
            e["trace"] = json!(null);
            j(e)
        }),
        ("32-exec-int-id.json".into(), {
            let mut e = envelope("x", "execution.started", 32);
            e["event_id"] = json!(6);
            j(e)
        }),
        ("33-exec-scalars.json".into(), {
            let mut e = envelope("x-scalars", "execution.completed", 33);
            e["payload"] = json!({"event_name": 7, "outcome_status": 1.5, "source_refs": "ref",
                "evidence_refs": 3});
            j(e)
        }),
        ("34-exec-outcome-container.json".into(), {
            let mut e = envelope("x-outcome-list", "execution.failed", 34);
            e["payload"] = json!({"outcome_status": ["bad"]});
            j(e)
        }),
        ("36-exec-empty-id.json".into(), {
            let mut e = envelope("x", "execution.started", 36);
            e["event_id"] = json!("");
            j(e)
        }),
        ("37-exec-null-id.json".into(), {
            let mut e = envelope("x", "execution.started", 37);
            e["event_id"] = json!(null);
            j(e)
        }),
        // Not an execution event type: nothing is projected.
        (
            "35-exec-other.json".into(),
            j(envelope("x-other", "execution.queued", 35)),
        ),
    ]
}

fn populate(root: &Path, files: &[(String, Vec<u8>)]) {
    let spool = root.join("spool");
    std::fs::create_dir_all(&spool).unwrap();
    for (name, bytes) in files {
        std::fs::write(spool.join(name), bytes).unwrap();
    }
}

/// Every file under `root`, relative path -> content. Failure reasons are parsed and the
/// wording of a JSON parse error, which differs between the two parsers, is cut to its prefix.
fn tree(root: &Path) -> BTreeMap<String, String> {
    fn walk(dir: &Path, base: &Path, out: &mut BTreeMap<String, String>) {
        let mut entries: Vec<_> = std::fs::read_dir(dir).unwrap().flatten().collect();
        entries.sort_by_key(|e| e.path());
        for e in entries {
            let p = e.path();
            let rel = p
                .strip_prefix(base)
                .unwrap()
                .to_string_lossy()
                .replace('\\', "/");
            if p.is_dir() {
                out.insert(format!("{rel}/"), String::new());
                walk(&p, base, out);
            } else {
                let bytes = std::fs::read(&p).unwrap();
                let mut text = String::from_utf8_lossy(&bytes).into_owned();
                if rel.contains("/reasons/") {
                    let mut v: Value = serde_json::from_str(&text).unwrap();
                    if let Some(r) = v["reason"].as_str() {
                        if r.starts_with("parse_error:") {
                            v["reason"] = json!("parse_error:");
                        }
                    }
                    text = v.to_string();
                }
                out.insert(rel, text);
            }
        }
    }
    let mut out = BTreeMap::new();
    walk(root, root, &mut out);
    out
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
        let mut cells = Vec::new();
        for (i, n) in names.iter().enumerate() {
            let cell = match row.get_ref(i).unwrap() {
                ValueRef::Null => "null".to_string(),
                ValueRef::Integer(v) => format!("int:{v}"),
                ValueRef::Real(f) => format!("real:{f}"),
                ValueRef::Text(t) => format!("text:{}", String::from_utf8_lossy(t)),
                ValueRef::Blob(_) => "blob".to_string(),
            };
            if table == "execution_events" && n == "event_id" {
                let t = cell.trim_start_matches("text:");
                assert!(
                    t.len() == 36 && t.as_bytes()[14] == b'4',
                    "event_id is not a uuid4: {t}"
                );
                cells.push("event_id=<uuid>".to_string());
            } else if table == "execution_events" && n == "created_at" {
                let t = cell.trim_start_matches("text:");
                let b = t.as_bytes();
                assert!(
                    t.len() == 19 && b[4] == b'-' && b[10] == b' ' && b[13] == b':',
                    "created_at is not a datetime('now') stamp: {t}"
                );
                cells.push("created_at=<now>".to_string());
            } else if n == "received_at" {
                let t = cell.trim_start_matches("text:");
                let b = t.as_bytes();
                assert!(
                    t.len() >= 25 && b[4] == b'-' && b[10] == b'T' && t.ends_with("+00:00"),
                    "received_at is not a Python isoformat UTC stamp: {t}"
                );
                cells.push("received_at=<now>".to_string());
            } else {
                cells.push(format!("{n}={cell}"));
            }
        }
        out.push(cells);
    }
    out
}

fn schema(db: &Path) -> Vec<(String, Option<String>)> {
    let conn = Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY).unwrap();
    let mut stmt = conn
        .prepare(
            "SELECT name, sql FROM sqlite_master WHERE name LIKE '%raw_claude_code_events%' \
             OR name LIKE 'idx_raw_cce_%' ORDER BY name",
        )
        .unwrap();
    stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))
        .unwrap()
        .map(Result::unwrap)
        .collect()
}

fn compare_dbs(a: &Path, b: &Path) {
    for (table, order) in [
        ("raw_claude_code_events", "event_id"),
        ("business_canonical_events", "event_id"),
        ("ai_canonical_events", "event_id"),
    ] {
        assert_eq!(
            dump(a, table, order),
            dump(b, table, order),
            "{table} differs"
        );
    }
    assert_eq!(schema(a), schema(b), "raw table schema differs");
    // Only a migrated database has the table; an empty one has none, in both.
    let has = |db: &Path| {
        Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY)
            .unwrap()
            .query_row(
                "SELECT count(*) FROM sqlite_master WHERE name = 'execution_events'",
                [],
                |r| r.get::<_, i64>(0),
            )
            .unwrap()
    };
    assert_eq!(has(a), has(b), "execution_events exists in only one");
    if has(a) == 1 {
        let (x, y) = (
            dump(a, "execution_events", "_built_from_event_id"),
            dump(b, "execution_events", "_built_from_event_id"),
        );
        assert_eq!(x, y, "execution_events differs");
    }
}

fn run_both(exe: &str, files: &[(String, Vec<u8>)], migrated: bool) -> (Value, Value) {
    let dir = tempfile::tempdir().unwrap();
    let (py_root, rs_root) = (dir.path().join("py-root"), dir.path().join("rs-root"));
    let (py_db, rs_db) = (dir.path().join("py.db"), dir.path().join("rs.db"));
    populate(&py_root, files);
    populate(&rs_root, files);
    if migrated {
        py(exe, BOOTSTRAP, &[py_db.to_str().unwrap()]).unwrap();
        py(exe, BOOTSTRAP, &[rs_db.to_str().unwrap()]).unwrap();
    }
    let py_res: Value = serde_json::from_str(
        &py(
            exe,
            PY_INGEST,
            &[py_root.to_str().unwrap(), py_db.to_str().unwrap()],
        )
        .unwrap(),
    )
    .unwrap();
    let r = ingest_pending(&rs_root, &rs_db).unwrap();
    let rs_res = json!({"processed": r.processed, "failed": r.failed, "skipped": r.skipped,
                        "lock_error": r.lock_error});
    assert_eq!(rs_res, py_res, "IngestResult differs");
    assert_eq!(tree(&rs_root), tree(&py_root), "spool trees differ");
    compare_dbs(&rs_db, &py_db);
    (rs_res, py_res)
}

#[test]
fn ingest_matches_python_on_a_migrated_database() {
    let Some(exe) = usable_python() else { return };
    let (res, _) = run_both(&exe, &inbox(), true);
    // The scenario must exercise every outcome.
    assert!(res["processed"].as_u64().unwrap() >= 8, "{res}");
    assert!(res["failed"].as_u64().unwrap() >= 8, "{res}");
}

#[test]
fn ingest_matches_python_on_an_empty_database() {
    let Some(exe) = usable_python() else { return };
    run_both(&exe, &inbox(), false);
}

/// A database that cannot be opened as one: Python raises `DatabaseError` for a file that is
/// not SQLite (filed without a prefix) and `OperationalError` for a directory (filed as
/// `sqlite_error:`); both must be filed the way Python files them.
#[test]
fn an_unusable_database_is_filed_the_way_python_files_it() {
    let Some(exe) = usable_python() else { return };
    let files: Vec<_> = inbox().into_iter().take(2).collect();
    for kind in ["garbage", "directory"] {
        let dir = tempfile::tempdir().unwrap();
        let (py_root, rs_root) = (dir.path().join("py-root"), dir.path().join("rs-root"));
        let (py_db, rs_db) = (dir.path().join("py.db"), dir.path().join("rs.db"));
        populate(&py_root, &files);
        populate(&rs_root, &files);
        for db in [&py_db, &rs_db] {
            if kind == "garbage" {
                std::fs::write(
                    db,
                    b"this is not a sqlite database, just text padding".repeat(40),
                )
                .unwrap();
            } else {
                std::fs::create_dir(db).unwrap();
            }
        }
        let py_res: Value = serde_json::from_str(
            &py(
                &exe,
                PY_INGEST,
                &[py_root.to_str().unwrap(), py_db.to_str().unwrap()],
            )
            .unwrap(),
        )
        .unwrap();
        let r = ingest_pending(&rs_root, &rs_db).unwrap();
        let rs_res = json!({"processed": r.processed, "failed": r.failed, "skipped": r.skipped,
                            "lock_error": r.lock_error});
        assert_eq!(rs_res, py_res, "{kind}: IngestResult differs");
        assert_eq!(tree(&rs_root), tree(&py_root), "{kind}: spool trees differ");
        assert_eq!(py_res["failed"], json!(2), "{kind}: {py_res}");
    }
}

#[test]
fn a_locked_database_skips_and_keeps_the_event() {
    let Some(exe) = usable_python() else { return };
    let dir = tempfile::tempdir().unwrap();
    let (py_root, rs_root) = (dir.path().join("py-root"), dir.path().join("rs-root"));
    let (py_db, rs_db) = (dir.path().join("py.db"), dir.path().join("rs.db"));
    let files: Vec<_> = inbox().into_iter().take(2).collect();
    populate(&py_root, &files);
    populate(&rs_root, &files);
    py(&exe, BOOTSTRAP, &[py_db.to_str().unwrap()]).unwrap();
    py(&exe, BOOTSTRAP, &[rs_db.to_str().unwrap()]).unwrap();

    let lock = |db: &Path| {
        let c = Connection::open(db).unwrap();
        c.execute_batch("BEGIN EXCLUSIVE").unwrap();
        c
    };
    let held = lock(&py_db);
    let py_res: Value = serde_json::from_str(
        &py(
            &exe,
            PY_INGEST,
            &[py_root.to_str().unwrap(), py_db.to_str().unwrap()],
        )
        .unwrap(),
    )
    .unwrap();
    drop(held);
    let held = lock(&rs_db);
    let r = ingest_pending(&rs_root, &rs_db).unwrap();
    drop(held);
    let rs_res = json!({"processed": r.processed, "failed": r.failed, "skipped": r.skipped,
                        "lock_error": r.lock_error});
    assert_eq!(rs_res, py_res);
    assert_eq!(
        py_res["lock_error"],
        json!(true),
        "the database was not locked: {py_res}"
    );
    assert_eq!(tree(&rs_root), tree(&py_root));
    compare_dbs(&rs_db, &py_db);
}

#[test]
fn stale_session_files_are_removed_like_python() {
    let Some(exe) = usable_python() else { return };
    let dir = tempfile::tempdir().unwrap();
    let (py_root, rs_root) = (dir.path().join("py-root"), dir.path().join("rs-root"));
    let me = std::process::id().to_string();
    for root in [&py_root, &rs_root] {
        let s = root.join(".sessions");
        std::fs::create_dir_all(&s).unwrap();
        for name in [
            format!("{me}.json"),
            "3999999.json".into(),
            "notapid.json".into(),
            "7.txt".into(),
        ] {
            std::fs::write(s.join(name), b"{}").unwrap();
        }
    }
    let db = dir.path().join("empty.db");
    py(&exe, BOOTSTRAP, &[db.to_str().unwrap()]).unwrap();
    py(
        &exe,
        PY_INGEST,
        &[py_root.to_str().unwrap(), db.to_str().unwrap()],
    )
    .unwrap();
    ingest_pending(&rs_root, &db).unwrap();
    let kept = |r: &Path| -> Vec<String> {
        let mut v: Vec<String> = std::fs::read_dir(r.join(".sessions"))
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        v.sort();
        v
    };
    assert_eq!(kept(&rs_root), kept(&py_root));
    assert!(
        kept(&py_root).contains(&format!("{me}.json")),
        "a live pid file was removed"
    );
    assert!(
        !kept(&py_root).contains(&"3999999.json".to_string()),
        "a dead pid file was kept"
    );
}

#[test]
fn writer_matches_python_byte_for_byte() {
    let Some(exe) = usable_python() else { return };
    let business = route_class(Routes {
        business: true,
        ai: false,
    });
    // An event type that requires payload keys.
    let required = ds_spool::writer::required_keys()
        .iter()
        .next()
        .map(|(t, k)| (t.clone(), k.clone()))
        .expect("the registry has an event type with required payload keys");
    let mut envs = vec![
        envelope("w1", &business, 1),
        {
            let mut e = envelope("w2", &business, 2);
            e.as_object_mut().unwrap().remove("schema_version");
            e
        },
        {
            let mut e = envelope("w3", &business, 3);
            e["payload"] = json!({"note": "café 😀 日本 \u{1} \"q\" \\ /"});
            e
        },
        json!({"event_id": "w4", "event_type": "zz.unregistered", "payload": null}),
        json!({"event_id": null, "event_type": business}),
        json!({"event_id": 7, "event_type": business}),
        // Required payload keys: all present, one missing, none, a non-dict payload.
        json!({"event_id": "r1", "event_type": required.0,
               "payload": required.1.iter().map(|k| (k.clone(), json!(1))).collect::<serde_json::Map<_, _>>()}),
        json!({"event_id": "r2", "event_type": required.0, "payload": {}}),
        json!({"event_id": "r3", "event_type": required.0}),
        json!({"event_id": "r4", "event_type": required.0, "payload": "text"}),
    ];
    envs.push(
        json!({"event_id": "w5", "event_type": business, "schema_version": 3, "z": 1, "a": 2}),
    );
    let dir = tempfile::tempdir().unwrap();
    let file = dir.path().join("envs.json");
    std::fs::write(&file, serde_json::to_vec(&envs).unwrap()).unwrap();
    let (py_root, rs_root) = (dir.path().join("py-root"), dir.path().join("rs-root"));
    let py_out: Vec<String> = serde_json::from_str(
        &py(
            &exe,
            PY_WRITE,
            &[file.to_str().unwrap(), py_root.to_str().unwrap()],
        )
        .unwrap(),
    )
    .unwrap();
    let rs_out: Vec<String> = envs
        .iter()
        .map(|e| match write_event(e, &rs_root) {
            Ok(_) => "ok".to_string(),
            Err(err) => format!("ValueError: {err}"),
        })
        .collect();
    assert_eq!(rs_out, py_out);
    assert_eq!(tree(&rs_root), tree(&py_root), "written spool trees differ");
    assert!(
        py_out
            .iter()
            .filter(|s| s.starts_with("ValueError"))
            .count()
            >= 2
    );
}

#[test]
fn a_missing_event_id_becomes_a_uuid_and_schema_version_defaults_to_one() {
    let dir = tempfile::tempdir().unwrap();
    let business = route_class(Routes {
        business: true,
        ai: false,
    });
    let path = write_event(
        &json!({"event_type": business, "payload": {"client_id": "c1"}}),
        dir.path(),
    )
    .unwrap();
    let written: Value = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
    let id = written["event_id"].as_str().unwrap();
    assert_eq!(
        path.file_name().unwrap().to_string_lossy(),
        format!("{id}.json")
    );
    assert!(ds_events::validator::uuid_ok(id) && id.len() == 36, "{id}");
    assert_eq!(written["schema_version"], json!(1));
    let keys: Vec<&String> = written.as_object().unwrap().keys().collect();
    assert_eq!(
        keys,
        ["event_type", "payload", "schema_version", "event_id"]
    );
}

#[test]
fn required_keys_json_matches_the_python_registry() {
    let Some(exe) = usable_python() else { return };
    let out = Command::new(&exe)
        .current_dir(repo_root())
        .env("PYTHONIOENCODING", "utf-8")
        .args(["rust/ds-spool/tools/gen_required_keys.py", "--stdout"])
        .output()
        .unwrap();
    assert!(
        out.status.success(),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    let want: Value = serde_json::from_slice(&out.stdout).unwrap();
    let have: Value = serde_json::from_str(include_str!("../required_keys.json")).unwrap();
    assert_eq!(
        have, want,
        "required_keys.json is stale: run `py rust/ds-spool/tools/gen_required_keys.py`"
    );
}
