//! End to end through the command line: migrate a database, spool three events, ingest them,
//! project them, read them back, submit an invalid one, rebuild.
//!
//! It needs no Python. `DS_CLI_BIN` points the test at another binary; CI sets it to the
//! stripped release build so the artifact that would ship is the one exercised.

use std::path::{Path, PathBuf};
use std::process::Output;

use rusqlite::Connection;
use serde_json::{json, Value};

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .unwrap()
}

fn binary() -> PathBuf {
    ds_golden::hermetic::input("DS_CLI_BIN")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(env!("CARGO_BIN_EXE_ds-rs")))
}

fn run(args: &[&str]) -> Output {
    ds_golden::hermetic::command(binary())
        .current_dir(repo_root())
        .args(args)
        .output()
        .unwrap()
}

fn ok(args: &[&str]) -> Value {
    let out = run(args);
    assert!(
        out.status.success(),
        "ds-rs {args:?} failed: {}",
        String::from_utf8_lossy(&out.stderr)
    );
    serde_json::from_slice(&out.stdout).unwrap_or_else(|e| {
        panic!(
            "ds-rs {args:?} printed no JSON ({e}): {}",
            String::from_utf8_lossy(&out.stdout)
        )
    })
}

fn path(p: &Path) -> &str {
    p.to_str().unwrap()
}

#[test]
fn the_command_line_runs_the_whole_pipeline() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("studio.db");
    let root = dir.path().join("spool");
    let migrations = repo_root().join("core/event_store/migrations");

    let migrated = ok(&[
        "db",
        "migrate",
        "--db",
        path(&db),
        "--migrations",
        path(&migrations),
    ]);
    let version = migrated["schema_version"].as_i64().unwrap();
    assert!(version >= 160, "migrated to {version}");
    assert_eq!(
        ok(&["db", "schema-version", "--db", path(&db)])["schema_version"],
        version
    );
    assert!(!ok(&["db", "schema-dump", "--db", path(&db)])["objects"]
        .as_array()
        .unwrap()
        .is_empty());

    let envelopes = [
        json!({"event_type": "client.created", "timestamp": "2026-03-01T10:00:01Z",
               "payload": {"client_id": "c-9", "name": "Nine"}}),
        json!({"event_type": "project.created", "timestamp": "2026-03-01T10:00:02Z",
               "project_id": "p-9", "payload": {"name": "Pnine"}}),
        json!({"event_type": "project.client_assigned", "timestamp": "2026-03-01T10:00:03Z",
               "project_id": "p-9", "payload": {"project_id": "p-9", "client_id": "c-9"}}),
    ];
    for (i, e) in envelopes.iter().enumerate() {
        let file = dir.path().join(format!("e{i}.json"));
        std::fs::write(&file, e.to_string()).unwrap();
        ok(&["spool", "write", "--root", path(&root), path(&file)]);
    }
    let ingested = ok(&["spool", "ingest", "--root", path(&root), "--db", path(&db)]);
    assert_eq!(ingested["processed"], 3, "{ingested}");
    assert_eq!(ingested["failed"], 0, "{ingested}");

    // The project projection runs before the client projection, so the assignment's foreign key
    // fails on this first pass and the event goes to the retry queue, as it does in Python.
    let ran = ok(&["projections", "run", "--db", path(&db)]);
    let count = |key: &str| -> i64 {
        ran.as_array()
            .unwrap()
            .iter()
            .map(|r| r[key].as_i64().unwrap_or(0))
            .sum()
    };
    assert_eq!(count("events_processed"), 2, "{ran}");
    let errors: Vec<&Value> = ran
        .as_array()
        .unwrap()
        .iter()
        .flat_map(|r| r["errors"].as_array().unwrap())
        .collect();
    assert_eq!(errors.len(), 1, "{ran}");
    assert!(errors[0].as_str().unwrap().contains("FOREIGN KEY"), "{ran}");

    // The retry is due after a second, and now the client exists.
    std::thread::sleep(std::time::Duration::from_millis(1100));
    ok(&["projections", "run", "--db", path(&db)]);

    let tables = || {
        let conn = Connection::open(&db).unwrap();
        let client: String = conn
            .query_row(
                "SELECT name FROM business_clients WHERE client_id = 'c-9'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        let assigned: String = conn
            .query_row(
                "SELECT client_id FROM business_projects WHERE project_id = 'p-9'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        (client, assigned)
    };
    assert_eq!(tables(), ("Nine".to_string(), "c-9".to_string()));

    let found = ok(&["events", "query", "--db", path(&db), "--type", "client.%"]);
    assert_eq!(found.as_array().unwrap().len(), 1, "{found}");

    // An envelope with no event id, type or timestamp is refused, and a failure event is
    // written in its place.
    let bad = dir.path().join("bad.json");
    std::fs::write(&bad, json!({"payload": {}}).to_string()).unwrap();
    let submitted = ok(&["events", "submit", "--db", path(&db), "--event", path(&bad)]);
    assert_eq!(submitted["written"], false);
    let failures = ok(&[
        "events",
        "query",
        "--db",
        path(&db),
        "--type",
        "event.validation.failed",
    ]);
    assert_eq!(failures.as_array().unwrap().len(), 1, "{failures}");

    // A rebuild clears the tables and replays to the same state.
    let rebuilt = ok(&["projections", "rebuild", "--db", path(&db), "--all"]);
    assert_eq!(rebuilt.as_array().unwrap().len(), 6);
    assert_eq!(tables(), ("Nine".to_string(), "c-9".to_string()));

    // Errors go to stderr with a failing exit code and nothing on stdout.
    let unknown = run(&[
        "projections",
        "rebuild",
        "--db",
        path(&db),
        "--projection",
        "nope",
    ]);
    assert!(!unknown.status.success());
    assert!(unknown.stdout.is_empty());
    assert!(String::from_utf8_lossy(&unknown.stderr).contains("not registered"));
}

#[test]
fn the_command_line_analyses_source_files_and_maps_a_tree() {
    let dir = tempfile::tempdir().unwrap();
    let before = dir.path().join("before.py");
    let after = dir.path().join("after.py");
    std::fs::write(
        &before,
        "def keep(a):\n    return a + 1\n\ndef gone():\n    return 0\n\ndef old_name(x):\n    return x * 2\n",
    )
    .unwrap();
    std::fs::write(
        &after,
        "def keep(a):\n    return a + 2\n\ndef new_name(y):\n    return y * 2\n\ndef fresh():\n    return 7\n",
    )
    .unwrap();

    let functions = ok(&["ast", "functions", path(&before)]);
    let names: Vec<&str> = functions
        .as_array()
        .unwrap()
        .iter()
        .map(|f| f["qualname"].as_str().unwrap())
        .collect();
    assert_eq!(names, ["keep", "gone", "old_name"]);
    assert_eq!(functions[0]["params"], json!(["a"]));
    assert_eq!(functions[0]["start_line"], 1);
    // The duplicate registry matches near copies by these; a function with none could only match exactly.
    assert!(functions[0]["grams"]
        .as_object()
        .is_some_and(|g| !g.is_empty()));

    let diff = ok(&["ast", "diff", path(&before), path(&after)]);
    let q = |key: &str| -> Vec<String> {
        diff[key]
            .as_array()
            .unwrap()
            .iter()
            .map(|f| f["qualname"].as_str().unwrap().to_string())
            .collect()
    };
    assert_eq!(q("added"), ["fresh"]);
    assert_eq!(q("removed"), ["gone"]);
    assert_eq!(diff["changed"][0]["before"]["qualname"], "keep");
    assert_eq!(diff["changed"][0]["docs_only"], false);
    assert_eq!(diff["renamed"][0]["before"]["qualname"], "old_name");
    assert_eq!(diff["renamed"][0]["after"]["qualname"], "new_name");

    // A file the analyser does not read, and one it cannot parse, are errors, not empty results.
    let text = dir.path().join("notes.txt");
    std::fs::write(&text, "x").unwrap();
    assert!(!run(&["ast", "functions", path(&text)]).status.success());
    let bad = dir.path().join("bad.py");
    std::fs::write(&bad, "def f(:\n").unwrap();
    let out = run(&["ast", "functions", path(&bad)]);
    assert!(!out.status.success());
    assert!(String::from_utf8_lossy(&out.stderr).contains("syntax error at line 1"));

    let root = dir.path().join("tree");
    std::fs::create_dir_all(root.join("sub")).unwrap();
    std::fs::write(root.join("sub/m.py"), "def m():\n    pass\n").unwrap();
    std::fs::write(root.join("lib.rs"), "pub fn l() {}\n").unwrap();
    let cache = dir.path().join("cache.json");
    let first = ok(&["repo-map", path(&root), "--cache", path(&cache)]);
    assert_eq!(first["analysed"], 2);
    assert_eq!(first["files"][0]["path"], "lib.rs");
    assert_eq!(first["files"][1]["path"], "sub/m.py");
    assert_eq!(first["files"][1]["functions"][0]["qualname"], "m");
    let second = ok(&["repo-map", path(&root), "--cache", path(&cache)]);
    assert_eq!(
        (second["analysed"].as_u64(), second["cached"].as_u64()),
        (Some(0), Some(2))
    );
}

#[test]
fn the_command_line_builds_a_context_packet() {
    let dir = tempfile::tempdir().unwrap();
    std::fs::write(
        dir.path().join("m.py"),
        "def a():\n    b()\n    c()\n\ndef b():\n    pass\n\ndef d():\n    a()\n",
    )
    .unwrap();
    let packet = ok(&[
        "context",
        path(dir.path()),
        "m.py",
        "a",
        "--max-callees",
        "1",
    ]);
    assert_eq!(packet["target"]["qualname"], "a");
    assert_eq!(packet["source"], "def a():\n    b()\n    c()");
    assert_eq!(packet["callees"][0]["name"], "b");
    assert_eq!(packet["callees"][0]["definitions"][0]["start_line"], 5);
    assert_eq!(packet["callees_omitted"], 1);
    assert_eq!(packet["callers"][0]["qualname"], "d");

    let out = run(&["context", path(dir.path()), "m.py", "zzz"]);
    assert!(!out.status.success());
    assert!(String::from_utf8_lossy(&out.stderr).contains("m.py defines no function zzz"));
}

#[test]
fn the_command_line_runs_the_egress_proxy_until_its_input_closes() {
    use std::io::{BufRead, BufReader, Read, Write};
    use std::net::{TcpListener, TcpStream};
    use std::process::Stdio;

    let origin = TcpListener::bind("127.0.0.1:0").unwrap();
    let origin_port = origin.local_addr().unwrap().port();
    std::thread::spawn(move || {
        if let Ok((mut c, _)) = origin.accept() {
            let mut buf = [0u8; 1024];
            let _ = c.read(&mut buf);
            let _ =
                c.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok");
        }
    });
    let dir = tempfile::tempdir().unwrap();
    let trace = dir.path().join("trace.jsonl");
    let mut child = ds_golden::hermetic::command(binary())
        .args(["egress", "--allow", "127.0.0.1", "--allow-private"])
        .args(["--port", &origin_port.to_string(), "--trace", path(&trace)])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let mut first = String::new();
    BufReader::new(child.stdout.as_mut().unwrap())
        .read_line(&mut first)
        .unwrap();
    let started: Value = serde_json::from_str(&first).unwrap();
    let port = started["port"].as_u64().unwrap();

    let mut s = TcpStream::connect(("127.0.0.1", port as u16)).unwrap();
    write!(s, "GET http://127.0.0.1:{origin_port}/hi HTTP/1.1\r\n\r\n").unwrap();
    let mut reply = String::new();
    s.read_to_string(&mut reply).unwrap();
    assert!(
        reply.starts_with("HTTP/1.1 200 OK") && reply.ends_with("ok"),
        "{reply}"
    );

    // Closing standard input stops it, and it exits cleanly.
    drop(child.stdin.take());
    assert!(child.wait().unwrap().success());
    let line: Value = serde_json::from_str(
        std::fs::read_to_string(&trace)
            .unwrap()
            .lines()
            .next()
            .unwrap(),
    )
    .unwrap();
    assert_eq!(
        (line["path"].as_str(), line["status"].as_u64()),
        (Some("/hi"), Some(200))
    );

    // No allow list is an error, not an open proxy.
    assert!(!run(&["egress"]).status.success());
}

#[test]
fn work_order_commands_preview_gates_and_store_artifacts() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("studio.db");
    let migrations = repo_root().join("core/event_store/migrations");
    ok(&[
        "db",
        "migrate",
        "--db",
        path(&db),
        "--migrations",
        path(&migrations),
    ]);

    // A work order of a declared type, two tasks (one open), no events: read straight into the
    // tables the gates read.
    let conn = Connection::open(&db).unwrap();
    conn.pragma_update(None, "foreign_keys", "OFF").unwrap();
    conn.execute(
        "INSERT INTO business_work_orders (work_order_id, project_id, title, status, created_at, \
         work_order_type) VALUES ('wo-1', 'p', 'smoke', 'pushed', '2026-01-01T00:00:00+00:00', \
         'data_pipeline')",
        [],
    )
    .unwrap();
    for (id, status, ac) in [
        ("t1", "complete", "TEST-CHECK: tests/test_x.py::test_a"),
        ("t2", "pending", "prose"),
    ] {
        conn.execute(
            "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, status, \
             created_at, updated_at, acceptance_criteria) \
             VALUES (?, 'wo-1', 'p', ?, ?, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', ?)",
            rusqlite::params![id, format!("task {id}"), status, ac],
        )
        .unwrap();
    }
    drop(conn);

    // No security-scan artifact yet: the gate has nothing to judge and says it did not look.
    let before = ok(&["work-order", "gates", "--db", path(&db), "wo-1"]);
    assert_eq!(before["ok"], true);
    assert_eq!(before["checks_run"], false);
    assert_eq!(before["overall"], "not_run");
    assert_eq!(before["gates_pass"], false);
    let gates = before["gates"].as_array().unwrap();
    let names: Vec<&str> = gates.iter().map(|g| g["gate"].as_str().unwrap()).collect();
    assert_eq!(
        names,
        [
            "security_scan",
            "executable_ac",
            "change_impact_affirmed",
            "structural_invariants",
            "phase"
        ]
    );
    assert_eq!(gates[0]["status"], "not_run");
    assert_eq!(gates[1]["status"], "not_run"); // the TEST-CHECK is registered and not run

    // Store a scan with provenance, then a BLOCKED one: the same gate now objects.
    let stored = ok(&[
        "work-order",
        "artifact",
        "set",
        "--db",
        path(&db),
        "wo-1",
        "security_scan",
        "--content",
        "All clear.",
        "--generator",
        "ds-rs smoke",
        "--commit",
        "abc123",
    ]);
    assert_eq!(stored["stored"], true);
    let got = ok(&[
        "work-order",
        "artifact",
        "get",
        "--db",
        path(&db),
        "wo-1",
        "security_scan",
    ]);
    assert_eq!(got["content"], "All clear.");
    assert_eq!(got["envelope"]["generator"], "ds-rs smoke");
    assert_eq!(got["envelope"]["head_commit_sha"], "abc123");
    let mid = ok(&["work-order", "gates", "--db", path(&db), "wo-1"]);
    assert_eq!(mid["gates"][0]["status"], "not_run"); // the commit comparison needs git
    ok(&[
        "work-order",
        "artifact",
        "set",
        "--db",
        path(&db),
        "wo-1",
        "security_scan",
        "--content",
        "Status: BLOCKED",
        "--generator",
        "ds-rs smoke",
    ]);
    let after = ok(&["work-order", "gates", "--db", path(&db), "wo-1"]);
    assert_eq!(after["gates"][0]["status"], "fail");
    assert_eq!(after["overall"], "fail");
    assert_eq!(
        after["gate_failures"][0],
        "security_scan: security-scan.md reports a BLOCKED finding"
    );
    let strict = run(&["work-order", "gates", "--strict", "--db", path(&db), "wo-1"]);
    assert!(!strict.status.success());

    let listed = ok(&[
        "work-order",
        "artifact",
        "list",
        "--db",
        path(&db),
        "wo-1",
        "security_scan",
    ]);
    assert_eq!(listed.as_array().unwrap().len(), 1);
    assert_eq!(listed[0]["instance_key"], "");
    assert_eq!(listed[0]["content"], "Status: BLOCKED");

    // A second instance, read from a file, under its own key.
    let file = dir.path().join("scan.txt");
    std::fs::write(&file, "from a file").unwrap();
    let stored = ok(&[
        "work-order",
        "artifact",
        "set",
        "--db",
        path(&db),
        "wo-1",
        "security_scan",
        "--key",
        "second",
        "--file",
        path(&file),
    ]);
    assert_eq!(stored["stored"], true);
    let second = ok(&[
        "work-order",
        "artifact",
        "get",
        "--db",
        path(&db),
        "wo-1",
        "security_scan",
        "--key",
        "second",
    ]);
    assert_eq!(second["content"], "from a file");
    assert_eq!(second["envelope"], Value::Null);
    let listed = ok(&[
        "work-order",
        "artifact",
        "list",
        "--db",
        path(&db),
        "wo-1",
        "security_scan",
    ]);
    assert_eq!(listed[1]["instance_key"], "second");

    let open = ok(&["work-order", "tasks-done", "--db", path(&db), "wo-1"]);
    assert_eq!(
        open["failures"][0],
        "tasks_done: 1 task(s) not marked done \u{2014} 'task t2' [pending]"
    );
    let missing = ok(&["work-order", "gates", "--db", path(&db), "nope"]);
    assert_eq!(missing["ok"], false);

    // A work order every previewed gate passes, so `--strict` lets it through: a type with no
    // gates, an operator-attested verdict standing in for executable checks.
    let conn = Connection::open(&db).unwrap();
    conn.pragma_update(None, "foreign_keys", "OFF").unwrap();
    conn.execute(
        "INSERT INTO business_work_order_types (type_id, label, pre_build_gate, post_build_gate) \
         VALUES ('bare', 'bare', NULL, NULL)",
        [],
    )
    .unwrap();
    conn.execute(
        "INSERT INTO business_work_orders (work_order_id, project_id, title, status, created_at, \
         work_order_type) VALUES ('wo-ok', 'p', 'clean', 'pushed', '2026-01-01T00:00:00+00:00', 'bare')",
        [],
    )
    .unwrap();
    // A locked brief, then a work order of a type the built-ins do not treat as UI work
    // closing after it: only a declared staling type makes the brief stale.
    conn.execute(
        "INSERT INTO business_design_briefs (brief_id, project_id, status, created_at, updated_at) \
         VALUES ('b1', 'pb', 'locked', '2026-03-01T00:00:00Z', '2026-03-02T00:00:00Z')",
        [],
    )
    .unwrap();
    conn.execute(
        "INSERT INTO business_work_orders (work_order_id, project_id, title, status, created_at, \
         closed_at, work_order_type) VALUES ('moved', 'pb', 'moved', 'closed', \
         '2026-01-01T00:00:00+00:00', '2026-04-01T00:00:00Z', 'custom_ui')",
        [],
    )
    .unwrap();
    conn.execute(
        "INSERT INTO business_work_orders (work_order_id, project_id, title, status, created_at, \
         work_order_type) VALUES ('wo-ui', 'pb', 'ui', 'pushed', '2026-01-01T00:00:00+00:00', \
         'ui_page')",
        [],
    )
    .unwrap();
    drop(conn);
    ok(&[
        "work-order",
        "artifact",
        "set",
        "--db",
        path(&db),
        "wo-ok",
        "review_verdict",
        "--content",
        "{\"passed\": true, \"certification_basis\": \"operator_attested\"}",
    ]);
    // A database older than the artifact write: the command reports that nothing was stored.
    let old_migrations = dir.path().join("old-migrations");
    std::fs::create_dir(&old_migrations).unwrap();
    std::fs::copy(
        migrations.join("144_wo_artifacts.sql"),
        old_migrations.join("144_wo_artifacts.sql"),
    )
    .unwrap();
    let old_db = dir.path().join("old.db");
    ok(&[
        "db",
        "migrate",
        "--db",
        path(&old_db),
        "--migrations",
        path(&old_migrations),
    ]);
    let refused = ok(&[
        "work-order",
        "artifact",
        "set",
        "--db",
        path(&old_db),
        "wo-1",
        "security_scan",
        "--content",
        "x",
    ]);
    assert_eq!(refused["stored"], false);
    let clean = ok(&[
        "work-order",
        "gates",
        "--strict",
        "--db",
        path(&db),
        "wo-ok",
    ]);
    assert_eq!(clean["gates_pass"], true);
    assert_eq!(clean["overall"], "pass");
    let by_default = ok(&["work-order", "gates", "--db", path(&db), "wo-ui"]);
    assert_eq!(by_default["gates"][0]["gate"], "design_brief_locked");
    assert_eq!(by_default["gates"][0]["status"], "pass");
    let declared = ok(&[
        "work-order",
        "gates",
        "--db",
        path(&db),
        "--staling-types",
        "custom_ui,ui_page",
        "wo-ui",
    ]);
    assert_eq!(declared["gates"][0]["status"], "fail");
    assert!(declared["gate_failures"][0]
        .as_str()
        .unwrap()
        .contains("Only custom_ui, ui_page work stales a brief"));
}
