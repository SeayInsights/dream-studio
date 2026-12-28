//! The scenario interpreter the CLI parity tests share.
//!
//! A scenario is the same JSON `tools/cmd_reference.py` runs through the real Python `ds`
//! (one fresh home, seeds, then `ds` steps). Here each `ds` step goes through
//! [`ds_cmds::answer`] on a home built by the Rust migration runner, and what it printed, how
//! it ended and what it left in the home are compared with the recorded Python answer.
//!
//! THE NORMALIZER: the Rust side and the recording run at different times in different
//! directories, so [`normalize`] rewrites (on both sides, identically) the home path to
//! `<HOME>`, `\r\n` to `\n` (Python's text stream translates on Windows only), ISO-8601 instants
//! and SQLite `datetime('now')` text to `<TS>`, `strftime('%Y%m%dT%H%M%SZ')` slugs to `<SLUG>`, and
//! uuid4s to `<UUID>`, the first eight characters of one at the start of a line (`ds files list`'s ID
//! column) to `<ID8>`, and sorts the items of a `"cleared": [...]` list (`ds diagnostics clear`
//! prints them in the directory's order, which differs between systems; [`sort_cleared`]). The
//! recording is stored already normalized, so a fixture made on one system holds on another, and
//! the lines a test says the port must decline are recorded as a bare `declined` marker (what
//! Python printed for them is a traceback or usage text full of this machine's paths). Nothing else is touched;
//! `the_normalizer_hides_only_what_it_names` proves a different count or status still differs.

#![allow(dead_code)]

use std::collections::HashMap;
use std::path::{Path, PathBuf};

use ds_cmds::{Answer, Ctx};
use ds_golden::{assert_same, golden, rust_bootstrap};
use regex::Regex;
use rusqlite::types::ValueRef;
use rusqlite::Connection;
use serde_json::{json, Map, Value};

pub struct Home {
    pub dir: tempfile::TempDir,
    pub home: PathBuf,
}

impl Home {
    pub fn db(&self) -> PathBuf {
        self.home.join("state").join("studio.db")
    }
}

pub fn new_home() -> Home {
    let dir = tempfile::tempdir().unwrap();
    let home = std::fs::canonicalize({
        let p = dir.path().join("home");
        std::fs::create_dir_all(p.join("state")).unwrap();
        p
    })
    .unwrap();
    let home = PathBuf::from(
        home.to_string_lossy()
            .strip_prefix(r"\\?\")
            .unwrap_or(&home.to_string_lossy())
            .to_string(),
    );
    let h = Home { dir, home };
    rust_bootstrap(&h.db());
    h
}

fn variants(home: &Path) -> Vec<String> {
    let s = home.to_string_lossy().into_owned();
    let mut v = vec![s.clone(), s.replace('\\', "\\\\"), s.replace('\\', "/")];
    v.sort_by_key(|x| std::cmp::Reverse(x.len()));
    v.dedup();
    v
}

/// `ds diagnostics clear` prints `cleared` in the order the directory yields its files, which
/// is the filesystem's and differs between operating systems; the product code keeps that
/// order on purpose (live Python on the same machine yields the same one). A recording made on
/// one system must still compare equal on another, so the items of a `"cleared": [...]` list
/// are put in sorted order on both sides of a comparison. Nothing else in the list changes: a
/// missing, extra or renamed entry, or different formatting, still makes the texts differ.
pub fn sort_cleared(text: &str) -> String {
    let list = Regex::new(r#"(?s)("cleared": \[\n)((?:    "[^\n]*\n)+)(  \])"#).unwrap();
    list.replace_all(text, |c: &regex::Captures| {
        let mut items: Vec<&str> = c[2]
            .lines()
            .map(|l| l.strip_suffix(',').unwrap_or(l))
            .collect();
        items.sort_unstable();
        format!("{}{}\n{}", &c[1], items.join(",\n"), &c[3])
    })
    .into_owned()
}

pub fn normalize(text: &str, home: &Path) -> String {
    let mut out = text.replace("\r\n", "\n");
    for v in variants(home) {
        out = out.replace(&v, "<HOME>");
    }
    // The separator after the home is the platform's; a recorded fixture must not be.
    let tail = Regex::new(r#"<HOME>[^"\s,]*"#).unwrap();
    out = tail
        .replace_all(&out, |m: &regex::Captures| {
            m[0].replace("\\\\", "/").replace('\\', "/")
        })
        .into_owned();
    let iso = Regex::new(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:\+00:00|Z)").unwrap();
    let now = Regex::new(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}").unwrap();
    let uuid =
        Regex::new(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}").unwrap();
    let out = sort_cleared(&out);
    let out = iso.replace_all(&out, "<TS>").into_owned();
    let out = now.replace_all(&out, "<TS>").into_owned();
    let out = Regex::new(r"\d{8}T\d{6}Z")
        .unwrap()
        .replace_all(&out, "<SLUG>")
        .into_owned();
    let out = mask_listed_ids(&out);
    uuid.replace_all(&out, "<UUID>").into_owned()
}

/// The first eight characters of a uuid4 that `ds files list` prints in the ID column. Only the rows
/// of that table are touched (the header names the columns), so another table whose first column
/// happens to look like eight hex digits, such as a work order id, is left alone.
fn mask_listed_ids(text: &str) -> String {
    let row = Regex::new(r"^[0-9a-f]{8}  ").unwrap();
    let mut in_table = false;
    let mut out = String::with_capacity(text.len());
    for line in text.split_inclusive('\n') {
        if line.starts_with("ID        NAME ") && line.contains("CATEGORY") {
            in_table = true;
        } else if in_table && !line.starts_with('-') && !row.is_match(line) {
            in_table = false;
        }
        if in_table && row.is_match(line) {
            out.push_str("<ID8>  ");
            out.push_str(&line[10..]);
        } else {
            out.push_str(line);
        }
    }
    out
}

pub fn normalize_value(v: &Value, home: &Path) -> Value {
    match v {
        Value::String(s) => Value::String(normalize(s, home)),
        Value::Array(a) => Value::Array(a.iter().map(|x| normalize_value(x, home)).collect()),
        Value::Object(o) => Value::Object(
            o.iter()
                .map(|(k, x)| (k.clone(), normalize_value(x, home)))
                .collect(),
        ),
        other => other.clone(),
    }
}

const TABLES: &[(&str, &str)] = &[
    (
        "business_work_order_artifacts",
        "work_order_id, kind, instance_key",
    ),
    ("ds_config", "key"),
    ("business_canonical_events", "event_id"),
    ("ai_canonical_events", "event_id"),
];

fn cell(v: ValueRef<'_>) -> Value {
    match v {
        ValueRef::Null => Value::Null,
        ValueRef::Integer(i) => json!(i),
        ValueRef::Real(f) => json!(f),
        ValueRef::Text(t) => json!(String::from_utf8_lossy(t)),
        ValueRef::Blob(b) => json!(b.iter().map(|x| format!("{x:02x}")).collect::<String>()),
    }
}

fn rows(conn: &Connection, sql: &str) -> Option<Value> {
    let mut stmt = conn.prepare(sql).ok()?;
    let n = stmt.column_count();
    let rows = stmt
        .query_map([], |r| {
            Ok(Value::Array(
                (0..n).map(|i| cell(r.get_ref(i).unwrap())).collect(),
            ))
        })
        .ok()?
        .map(|r| r.unwrap())
        .collect();
    Some(Value::Array(rows))
}

pub fn snapshot(h: &Home) -> Value {
    let conn = Connection::open(h.db()).unwrap();
    let mut tables = Map::new();
    for (table, order) in TABLES {
        let r = rows(&conn, &format!("SELECT * FROM {table} ORDER BY {order}"));
        tables.insert((*table).into(), r.unwrap_or(Value::Null));
    }
    let files = h.home.join("state").join("files.db");
    let files_db = if files.exists() {
        let c = Connection::open(&files).unwrap();
        rows(&c, "SELECT * FROM ds_files ORDER BY name, version").unwrap_or(Value::Null)
    } else {
        json!("absent")
    };
    let mut spool = Map::new();
    for state in ["spool", "processing", "processed", "failed"] {
        let dir = h.home.join("events").join(state);
        if dir.is_dir() {
            let mut names: Vec<String> = std::fs::read_dir(&dir)
                .unwrap()
                .filter_map(|e| e.ok())
                .map(|e| e.file_name().to_string_lossy().into_owned())
                .filter(|n| n.ends_with(".json"))
                .collect();
            names.sort();
            spool.insert(state.into(), json!(names));
        }
    }
    let diag = h.home.join("state").join("diagnostics");
    let diagnostics = if diag.is_dir() {
        let mut m = Map::new();
        let mut entries: Vec<_> = std::fs::read_dir(&diag)
            .unwrap()
            .filter_map(|e| e.ok())
            .collect();
        entries.sort_by_key(|e| e.file_name());
        for e in entries {
            let text = String::from_utf8_lossy(&std::fs::read(e.path()).unwrap()).into_owned();
            m.insert(e.file_name().to_string_lossy().into_owned(), json!(text));
        }
        Value::Object(m)
    } else {
        Value::Null
    };
    json!({"tables": tables, "files_db": files_db, "spool": spool, "diagnostics": diagnostics})
}

/// Run the scenario through the port. A `ds` step that the port declines is recorded as
/// `{"declined": true}`.
pub fn rust_run(h: &Home, scenario: &Value) -> Vec<Value> {
    let mut out = Vec::new();
    for step in scenario["steps"].as_array().unwrap() {
        match step["kind"].as_str().unwrap() {
            "sql" => {
                let conn = Connection::open(h.db()).unwrap();
                let params: Vec<rusqlite::types::Value> = step["params"]
                    .as_array()
                    .map(|a| {
                        a.iter()
                            .map(|p| match p {
                                Value::Null => rusqlite::types::Value::Null,
                                Value::Number(n) if n.is_i64() => {
                                    rusqlite::types::Value::Integer(n.as_i64().unwrap())
                                }
                                Value::String(s) => rusqlite::types::Value::Text(s.clone()),
                                other => panic!("unsupported seed parameter {other}"),
                            })
                            .collect()
                    })
                    .unwrap_or_default();
                conn.execute(
                    step["sql"].as_str().unwrap(),
                    rusqlite::params_from_iter(params),
                )
                .unwrap();
            }
            "write" => {
                let path = h.home.join(step["path"].as_str().unwrap());
                std::fs::create_dir_all(path.parent().unwrap()).unwrap();
                std::fs::write(path, step["text"].as_str().unwrap()).unwrap();
            }
            "ds" => out.push(ds_step(h, step)),
            other => panic!("unknown step kind {other}"),
        }
    }
    out
}

fn ds_step(h: &Home, step: &Value) -> Value {
    let home = h.home.to_string_lossy().into_owned();
    let mut args: Vec<String> = Vec::new();
    if step["home"].as_bool() != Some(false) {
        args.push("--home".into());
        args.push(home.clone());
    }
    for a in step["args"].as_array().unwrap() {
        args.push(a.as_str().unwrap().replace("{HOME}", &home));
    }
    let env: HashMap<String, String> = step["env"]
        .as_object()
        .map(|m| {
            m.iter()
                .map(|(k, v)| (k.clone(), v.as_str().unwrap().replace("{HOME}", &home)))
                .collect()
        })
        .unwrap_or_default();
    let var = |name: &str| env.get(name).cloned();
    let stdin_text = step["stdin"].as_str().unwrap_or("").as_bytes().to_vec();
    let stdin = || stdin_text.clone();
    let now = ds_cmds::live::now;
    let new_id = ds_cmds::live::new_id;
    let ctx = Ctx {
        var: &var,
        cwd: h.home.clone(),
        now: &now,
        new_id: &new_id,
        stdin: &stdin,
    };
    match ds_cmds::answer(&args, &ctx) {
        None => json!({"declined": true}),
        Some(Answer {
            stdout,
            stderr,
            code,
        }) => json!({
            "stdout": stdout,
            "stderr": stderr,
            "code": code,
            "snapshot": snapshot(h),
        }),
    }
}

/// Compare the port with the recorded Python answer, step by step.
pub fn check(name: &str, scenario: &Value) {
    let h = new_home();
    let got = rust_run(&h, scenario);
    let want = golden(env!("CARGO_MANIFEST_DIR"), name, scenario, |py| {
        let dir = tempfile::tempdir().unwrap();
        let home = std::fs::canonicalize({
            let p = dir.path().join("home");
            std::fs::create_dir_all(p.join("state")).unwrap();
            p
        })
        .unwrap();
        let home = PathBuf::from(
            home.to_string_lossy()
                .strip_prefix(r"\\?\")
                .unwrap_or(&home.to_string_lossy())
                .to_string(),
        );
        py.bootstrap(&home.join("state").join("studio.db"));
        let file = dir.path().join("scenario.json");
        std::fs::write(&file, serde_json::to_vec(scenario).unwrap()).unwrap();
        let printed = py.script(
            "rust/ds-cmds/tools/cmd_reference.py",
            &[file.to_str().unwrap(), home.to_str().unwrap()],
        );
        // The recording is stored normalized, so it reads the same whichever system made it
        // (line endings, path separators, directory order, clocks and ids) and the live
        // re-check in CI compares like with like.
        let recorded: Value = serde_json::from_str(&printed)
            .unwrap_or_else(|e| panic!("reference output is JSON: {e}: {printed:.300}"));
        normalize_value(&recorded, &home)
    });
    let want_steps = want["steps"].as_array().unwrap();
    assert_eq!(got.len(), want_steps.len(), "{name}: step count");
    let ds_steps: Vec<&Value> = scenario["steps"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|s| s["kind"] == "ds")
        .collect();
    for (i, ((g, w), step)) in got.iter().zip(want_steps).zip(ds_steps).enumerate() {
        let what = format!("{name} step {i} {:?}", step["args"]);
        if step["declines"].as_bool() == Some(true) {
            assert_eq!(
                g,
                &json!({"declined": true}),
                "{what}: the port must decline"
            );
            continue;
        }
        assert!(
            g.get("declined").is_none(),
            "{what}: the port declined a line Python answers: {step}"
        );
        let n = |v: &Value| normalize_value(v, &h.home);
        for key in ["stdout", "stderr", "code", "snapshot"] {
            assert_same(&n(&g[key]), &n(&w[key]), &format!("{what} {key}"));
        }
    }
}

pub fn sql(sql: &str, params: Vec<Value>) -> Value {
    json!({"kind": "sql", "sql": sql, "params": params})
}

pub fn write(path: &str, text: &str) -> Value {
    json!({"kind": "write", "path": path, "text": text})
}

pub fn ds(args: &[&str]) -> Value {
    json!({"kind": "ds", "args": args})
}

pub fn ds_declines(args: &[&str]) -> Value {
    json!({"kind": "ds", "args": args, "declines": true})
}

pub fn ds_env(args: &[&str], env: Value) -> Value {
    json!({"kind": "ds", "args": args, "env": env})
}

pub fn ds_env_declines(args: &[&str], env: Value) -> Value {
    json!({"kind": "ds", "args": args, "env": env, "declines": true})
}

/// One escalation artifact row.
pub fn escalation_row(wo: &str, key: &str, content: &str, stamp: &str) -> Value {
    sql(
        "INSERT INTO business_work_order_artifacts \
         (work_order_id, kind, instance_key, content, created_at, updated_at) \
         VALUES (?, 'escalation', ?, ?, ?, ?)",
        vec![
            wo.into(),
            key.into(),
            content.into(),
            stamp.into(),
            stamp.into(),
        ],
    )
}
