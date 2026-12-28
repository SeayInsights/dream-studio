//! Parity between `core.work_orders.artifacts` / `artifact_envelope` and
//! `ds_authority::artifacts`: the same scripted writes and reads go through both, on the same
//! clock and with the same commit id, into two databases, and every result and every stored
//! row (by column and storage class) is compared. The stored envelope text is therefore
//! compared byte for byte, in both directions: the database the port wrote is read back by
//! Python as well. Also covered: the schemas older than the write (no table, no
//! `instance_key` column, a CHECK that predates `impact_affirmation`), where Python returns
//! False and so must the port.
//! Skipped, with a message, when no Python 3.11+ that can import `core` is found.

mod common;

use std::path::Path;

use ds_authority::artifacts::{
    get_wo_artifact_envelope, list_artifacts_by_kind, list_wo_artifacts, set_wo_artifact,
    Provenance, VALID_KINDS,
};
use rusqlite::Connection;
use serde_json::{json, Value};

const PY_OPS: &str = r#"
import datetime as d, json, sys
from pathlib import Path
from core.work_orders import artifacts as A
from core.work_orders import artifact_envelope as E

CURRENT = [None]
SHA = [None]
class FakeDT(d.datetime):
    @classmethod
    def now(cls, tz=None):
        return d.datetime.fromisoformat(CURRENT[0])
A.datetime = FakeDT
E.datetime = FakeDT
E.git_head_sha = lambda root: SHA[0]

db = Path(sys.argv[1])
ops = json.load(open(sys.argv[2], encoding='utf-8'))
out = []
for op in ops:
    CURRENT[0] = op.get("now", "2030-01-01T00:00:00+00:00")
    SHA[0] = op.get("sha")
    try:
        k = op["op"]
        if k == "set":
            kwargs = {"instance_key": op.get("key", ""), "db_path": db}
            if op.get("generator") is not None:
                kwargs["generator"] = op["generator"]
            out.append(A.set_wo_artifact(op["wo"], op["kind"], op["content"], **kwargs))
        elif k == "get":
            content, env = A.get_wo_artifact_envelope(op["wo"], op["kind"], instance_key=op.get("key", ""), db_path=db)
            out.append([content, None if env is None else repr(env)])
        elif k == "list":
            out.append([list(x) for x in A.list_wo_artifacts(op["wo"], op["kind"], db_path=db)])
        elif k == "bykind":
            out.append([list(x) for x in A.list_artifacts_by_kind(op["kind"], db_path=db)])
        elif k == "unwrap":
            c, e = E.unwrap(op["content"])
            out.append([c, None if e is None else repr(e)])
        elif k == "kinds":
            out.append(sorted(A.VALID_KINDS))
    except Exception as e:
        out.append("error:" + type(e).__name__)
sys.stdout.reconfigure(encoding="utf-8")
print(json.dumps(out))
"#;

fn script() -> Vec<Value> {
    let mut ops: Vec<Value> = Vec::new();
    let mut n = 0;
    let mut now = || {
        n += 1;
        format!(
            "2030-01-01T00:{:02}:{:02}.{:06}+00:00",
            n / 60,
            n % 60,
            n * 7
        )
    };
    let contents = [
        "plain text".to_string(),
        "".to_string(),
        "line one\nline two\r\n\ttabbed \"quoted\" back\\slash".to_string(),
        "caf\u{e9} \u{1f600} \u{7f} \u{1} \u{2028} \u{feff}".to_string(),
        json!({"passed": true, "n": [1, 2.5, null]}).to_string(),
        // Text that is itself an envelope, and text that only looks like JSON.
        "{\"__ds_envelope__\": 1, \"generator\": \"inner\", \"content\": \"nested\"}".to_string(),
        "{\"__ds_envelope__\": 1, \"generator\": \"inner\", \"content\": 5}".to_string(),
        "{\"__ds_envelope__\": 1}".to_string(),
        "  {\"__ds_envelope__\": 1, \"content\": \"lstrip\"}".to_string(),
        "{not json".to_string(),
        "[1, 2]".to_string(),
        "{\"a\": 1}".to_string(),
        "x".repeat(5000),
    ];
    for (i, content) in contents.iter().enumerate() {
        for (g, generator) in [
            None,
            Some("ds work-order verify"),
            Some("g\u{e9}n\u{e9}rateur \"x\""),
        ]
        .into_iter()
        .enumerate()
        {
            let wo = format!("wo-{i}");
            let kind = VALID_KINDS[(i + g) % VALID_KINDS.len()];
            let key = if (i + g) % 3 == 0 { "" } else { "instance-a" };
            let sha = if g == 1 {
                Some("0123456789abcdef0123456789abcdef01234567")
            } else {
                None
            };
            ops.push(
                json!({"op": "set", "wo": wo, "kind": kind, "key": key, "content": content,
                            "generator": generator, "sha": sha, "now": now()}),
            );
            ops.push(json!({"op": "get", "wo": wo, "kind": kind, "key": key}));
            ops.push(json!({"op": "list", "wo": wo, "kind": kind}));
        }
        ops.push(json!({"op": "unwrap", "content": content}));
    }
    // The same key written twice: created_at stays, updated_at and content move.
    for round in 0..3 {
        ops.push(
            json!({"op": "set", "wo": "upsert", "kind": "report", "key": "k",
                        "content": format!("round {round}"), "generator": "g",
                        "sha": format!("sha{round}"), "now": now()}),
        );
    }
    ops.push(json!({"op": "get", "wo": "upsert", "kind": "report", "key": "k"}));
    // Several instance keys of one kind, listed in key order.
    for key in ["b", "a", "", "c\u{e9}", "A"] {
        ops.push(
            json!({"op": "set", "wo": "multi", "kind": "eval", "key": key,
                        "content": format!("eval {key}"), "now": now()}),
        );
    }
    // Rows written at the same instant: listed by work order, then instance key.
    let tie = "2031-01-01T00:00:00+00:00";
    for (wo, key) in [
        ("tie-b", "a"),
        ("tie-a", "b"),
        ("tie-a", "a"),
        ("tie-b", "b"),
    ] {
        ops.push(json!({"op": "set", "wo": wo, "kind": "context", "key": key,
                        "content": format!("{wo}/{key}"), "now": tie}));
    }
    // The same text under two work orders (a unique index on content, if any, objects).
    for wo in ["dup-a", "dup-b"] {
        ops.push(json!({"op": "set", "wo": wo, "kind": "context", "key": "z",
                        "content": "same text", "now": now()}));
    }
    ops.push(json!({"op": "kinds"}));
    ops.push(json!({"op": "list", "wo": "multi", "kind": "eval"}));
    ops.push(json!({"op": "list", "wo": "multi", "kind": "report"}));
    ops.push(json!({"op": "bykind", "kind": "eval"}));
    ops.push(json!({"op": "bykind", "kind": "report"}));
    ops.push(json!({"op": "bykind", "kind": "context"}));
    // Refusals and absences.
    ops.push(json!({"op": "set", "wo": "w", "kind": "not_a_kind", "content": "x", "now": now()}));
    ops.push(json!({"op": "set", "wo": "w", "kind": "", "content": "x", "now": now()}));
    ops.push(json!({"op": "get", "wo": "absent", "kind": "report", "key": ""}));
    ops.push(json!({"op": "get", "wo": "absent", "kind": "bogus", "key": "x"}));
    // Reads of one fixed row, for a database whose row cannot be read.
    ops.push(json!({"op": "get", "wo": "wo-1", "kind": "report", "key": ""}));
    ops.push(json!({"op": "list", "wo": "wo-1", "kind": "report"}));
    ops.push(json!({"op": "bykind", "kind": "report"}));
    ops
}

/// What Python's `except Exception` records for a failed operation.
fn error_name(e: &ds_authority::AuthorityError) -> Value {
    match e {
        ds_authority::AuthorityError::Unsupported(_) => json!("error:ValueError"),
        ds_authority::AuthorityError::Sqlite(e) => {
            json!(format!(
                "error:{}",
                ds_authority::error::py_exception_class(e)
            ))
        }
        other => panic!("unexpected failure {other}"),
    }
}

fn rust_ops(conn: &Connection, ops: &[Value]) -> Vec<Value> {
    ops.iter()
        .map(|op| {
            let s = |k: &str| op[k].as_str().unwrap_or("");
            let key = s("key");
            match op["op"].as_str().unwrap() {
                "set" => {
                    let now = op["now"].as_str().unwrap_or("2030-01-01T00:00:00+00:00");
                    let prov = op["generator"].as_str().map(|g| Provenance {
                        generator: g,
                        head_commit_sha: op["sha"].as_str(),
                        created_at: now,
                    });
                    match set_wo_artifact(
                        conn,
                        s("wo"),
                        s("kind"),
                        s("content"),
                        key,
                        now,
                        prov.as_ref(),
                    ) {
                        Ok(b) => json!(b),
                        Err(e) => error_name(&e),
                    }
                }
                "get" => match get_wo_artifact_envelope(conn, s("wo"), s("kind"), key) {
                    Ok((c, e)) => json!([c, e.map(|e| e.py_repr())]),
                    Err(e) => error_name(&e),
                },
                "list" => match list_wo_artifacts(conn, s("wo"), s("kind")) {
                    Ok(rows) => json!(rows.iter().map(|(k, c)| json!([k, c])).collect::<Vec<_>>()),
                    Err(e) => error_name(&e),
                },
                "bykind" => match list_artifacts_by_kind(conn, s("kind")) {
                    Ok(rows) => json!(rows
                        .iter()
                        .map(|(a, b, c, d)| json!([a, b, c, d]))
                        .collect::<Vec<_>>()),
                    Err(e) => error_name(&e),
                },
                "kinds" => {
                    let mut kinds: Vec<&str> = VALID_KINDS.to_vec();
                    kinds.sort();
                    json!(kinds)
                }
                "unwrap" => {
                    let (c, e) = ds_authority::artifacts::unwrap(Some(s("content"))).unwrap();
                    json!([c, e.map(|e| e.py_repr())])
                }
                other => panic!("op {other}"),
            }
        })
        .collect()
}

fn run_pair(
    exe: &str,
    prepare: impl Fn(&Path),
    expect_rows: bool,
) -> (usize, usize, std::collections::BTreeSet<String>) {
    let dir = tempfile::tempdir().unwrap();
    let (py_db, rs_db) = (dir.path().join("py.db"), dir.path().join("rs.db"));
    for db in [&py_db, &rs_db] {
        prepare(db);
    }
    let ops = script();
    let ops_file = dir.path().join("ops.json");
    std::fs::write(&ops_file, serde_json::to_vec(&ops).unwrap()).unwrap();
    let want: Vec<Value> = serde_json::from_str(
        &common::py(
            exe,
            PY_OPS,
            &[py_db.to_str().unwrap(), ops_file.to_str().unwrap()],
        )
        .expect("python ops"),
    )
    .unwrap();
    let conn = Connection::open(&rs_db).unwrap();
    let got = rust_ops(&conn, &ops);
    drop(conn);
    assert_eq!(got.len(), want.len());
    for (i, (g, w)) in got.iter().zip(&want).enumerate() {
        assert_eq!(g, w, "op {i}: {}", ops[i]);
    }
    let rows = if rust_has_table(&rs_db) {
        let (a, b) = (
            common::dump(
                &rs_db,
                "business_work_order_artifacts",
                "work_order_id, kind, content, created_at",
            ),
            common::dump(
                &py_db,
                "business_work_order_artifacts",
                "work_order_id, kind, content, created_at",
            ),
        );
        assert_eq!(a, b, "stored rows differ");
        a.len()
    } else {
        0
    };
    assert_eq!(rows > 0, expect_rows);
    let trues = want.iter().filter(|v| **v == json!(true)).count();
    let errors = want
        .iter()
        .filter_map(|v| v.as_str())
        .filter(|s| s.starts_with("error:"))
        .map(String::from)
        .collect();
    (rows, trues, errors)
}

fn rust_has_table(db: &Path) -> bool {
    Connection::open(db)
        .unwrap()
        .query_row(
            "SELECT count(*) FROM sqlite_master WHERE type='table' \
             AND name='business_work_order_artifacts'",
            [],
            |r| r.get::<_, i64>(0),
        )
        .unwrap()
        > 0
}

fn bootstrap(exe: &str) -> impl Fn(&Path) + '_ {
    move |db: &Path| {
        common::py(
            exe,
            "import sys; from pathlib import Path; \
             from core.config.sqlite_bootstrap import bootstrap_database; \
             bootstrap_database(Path(sys.argv[1]))",
            &[db.to_str().unwrap()],
        )
        .unwrap();
    }
}

fn migrations(files: &'static [&'static str]) -> impl Fn(&Path) {
    move |db: &Path| {
        let conn = Connection::open(db).unwrap();
        for f in files {
            let sql = std::fs::read_to_string(
                common::repo_root()
                    .join("core/event_store/migrations")
                    .join(f),
            )
            .unwrap();
            conn.execute_batch(&sql).unwrap();
        }
    }
}

#[test]
fn artifacts_and_envelopes_match_python_on_the_head_schema() {
    let Some(exe) = common::usable_python() else {
        return;
    };
    let (rows, trues, errors) = run_pair(&exe, bootstrap(&exe), true);
    assert_eq!(
        errors.iter().map(String::as_str).collect::<Vec<_>>(),
        ["error:ValueError"]
    );
    assert!(rows > 40 && trues > 40, "{rows} rows, {trues} writes");
}

#[test]
fn a_schema_older_than_the_write_is_a_no_op_in_both() {
    let Some(exe) = common::usable_python() else {
        return;
    };
    // 144 only: no instance_key column. 144 + 152: the CHECK predates impact_affirmation.
    let (rows_144, trues_144, _) = run_pair(&exe, migrations(&["144_wo_artifacts.sql"]), false);
    assert_eq!((rows_144, trues_144), (0, 0));
    let (rows_152, trues_152, _) = run_pair(
        &exe,
        migrations(&["144_wo_artifacts.sql", "152_wo_artifacts_instance_key.sql"]),
        true,
    );
    assert!(rows_152 > 0 && trues_152 > 0);
    // No table at all: every write is a no-op, every read is empty.
    let (rows_none, trues_none, _) = run_pair(
        &exe,
        |db| {
            Connection::open(db)
                .unwrap()
                .execute_batch("CREATE TABLE unrelated (a)")
                .unwrap()
        },
        false,
    );
    assert_eq!((rows_none, trues_none), (0, 0));
}

#[test]
fn faults_that_are_not_a_stale_schema_are_raised_by_both() {
    let Some(exe) = common::usable_python() else {
        return;
    };
    let boot = bootstrap(&exe);
    // A unique index on `content`: an IntegrityError that is not the `kind` CHECK, so Python
    // raises it (only the CHECK is the documented no-op).
    let (rows, trues, errors) = run_pair(
        &exe,
        |db| {
            boot(db);
            Connection::open(db)
                .unwrap()
                .execute_batch(
                    "CREATE UNIQUE INDEX ux_content ON business_work_order_artifacts(content)",
                )
                .unwrap();
        },
        true,
    );
    assert!(rows > 20 && trues > 20, "{rows} rows, {trues} writes");
    assert!(errors.contains("error:IntegrityError"), "{errors:?}");
    // A column the write names is gone, and it is not `instance_key`: an OperationalError
    // that is not a stale schema, so it is raised, not reported as a no-op.
    let (rows, trues, errors) = run_pair(
        &exe,
        |db| {
            boot(db);
            let conn = Connection::open(db).unwrap();
            let indexes: Vec<String> = conn
                .prepare(
                    "SELECT name FROM sqlite_master WHERE type='index' \
                     AND tbl_name='business_work_order_artifacts' AND sql IS NOT NULL",
                )
                .unwrap()
                .query_map([], |r| r.get(0))
                .unwrap()
                .map(|r| r.unwrap())
                .collect();
            for name in indexes {
                conn.execute(&format!("DROP INDEX {name}"), []).unwrap();
            }
            conn.execute(
                "ALTER TABLE business_work_order_artifacts DROP COLUMN updated_at",
                [],
            )
            .unwrap();
        },
        false,
    );
    assert_eq!((rows, trues), (0, 0));
    assert!(errors.contains("error:OperationalError"), "{errors:?}");
    // A relation that cannot be read: the row's content is a blob SQLite refuses to build.
    // Python's reads only forgive an OperationalError, so a DataError is raised, and so must
    // the port's.
    let (rows, trues, errors) = run_pair(
        &exe,
        |db| {
            let conn = Connection::open(db).unwrap();
            conn.execute_batch(
                "CREATE VIEW business_work_order_artifacts AS SELECT 'wo-1' AS work_order_id, \
                 'report' AS kind, '' AS instance_key, zeroblob(2000000000) AS content, \
                 't' AS created_at, 't' AS updated_at",
            )
            .unwrap();
        },
        false,
    );
    assert_eq!((rows, trues), (0, 0));
    assert!(errors.contains("error:DataError"), "{errors:?}");
}
