//! The scenario interpreter the door parity tests share: the same steps `tools/door_reference.py`
//! runs through the Python code, run here through the port. A scenario is a fresh home (a
//! database at the head schema, a spool root) and a work root holding any git repositories the
//! steps build; each `door` step runs on a pinned clock and ends in a snapshot of the tables
//! and the spool, which is what the two sides are compared on.

#![allow(dead_code)]

use std::path::{Path, PathBuf};
use std::sync::Once;

use ds_doors::{Clock, DoorError, Env, Ids};
use ds_golden::hermetic;
use ds_golden::{assert_same, golden, rust_bootstrap};
use ds_projections::Instant;
use rusqlite::types::ValueRef;
use rusqlite::Connection;
use serde_json::{json, Map, Value};

const REFERENCE: &str = include_str!("../../tools/door_reference.py");
const READ_REFERENCE: &str = include_str!("../../tools/read_reference.py");

static ENV: Once = Once::new();

/// Git speaks the same language to both sides, and neither side inherits the developer's
/// `GIT_DIR`, `CLAUDE_CODE` or `DS_ACTIVE_TASK_PATH` (`hermetic` removes them from the process,
/// which is what the doors under test read). The scenario's own `git` calls set
/// `GIT_TERMINAL_PROMPT=0` themselves: it is a `GIT_*` name, so a process-wide setting would be
/// cleaned away again.
pub fn pin_environment() {
    ENV.call_once(|| {
        hermetic::scrub_process();
        std::env::set_var("LC_ALL", "C");
    });
}

const TABLES: &[(&str, &str)] = &[
    ("business_work_orders", "work_order_id"),
    ("business_tasks", "task_id"),
    (
        "business_work_order_artifacts",
        "work_order_id, kind, instance_key",
    ),
    ("business_canonical_events", "event_id"),
    ("business_milestones", "milestone_id"),
    ("work_order_dependencies", "work_order_id, depends_on_id"),
    ("ds_config", "key"),
];

pub fn clock(s: &str) -> Instant {
    // `YYYY-MM-DDTHH:MM:SS[.ffffff]+00:00`
    let (date, rest) = s.split_once('T').expect("iso clock");
    let time = rest.trim_end_matches("+00:00");
    let mut d = date.split('-').map(|p| p.parse::<i64>().unwrap());
    let (y, m, day) = (d.next().unwrap(), d.next().unwrap(), d.next().unwrap());
    let (hms, frac) = time.split_once('.').unwrap_or((time, ""));
    let mut t = hms.split(':').map(|p| p.parse::<i64>().unwrap());
    let (hh, mm, ss) = (t.next().unwrap(), t.next().unwrap(), t.next().unwrap());
    let micros: u32 = if frac.is_empty() {
        0
    } else {
        format!("{frac:0<6}")[..6].parse().unwrap()
    };
    // days from civil (Howard Hinnant)
    let y = if m <= 2 { y - 1 } else { y };
    let era = y.div_euclid(400);
    let yoe = y.rem_euclid(400);
    let mp = (m + 9) % 12;
    let doy = (153 * mp + 2) / 5 + day - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    let days = era * 146_097 + doe - 719_468;
    Instant::new(days * 86_400 + hh * 3600 + mm * 60 + ss, micros)
}

pub struct Home {
    pub dir: tempfile::TempDir,
    pub home: PathBuf,
    pub root: PathBuf,
}

impl Home {
    pub fn db(&self) -> PathBuf {
        self.home.join("state").join("studio.db")
    }
    pub fn spool(&self) -> PathBuf {
        self.home.join("events")
    }
}

fn norm_variants(root: &Path) -> Vec<String> {
    let s = root.to_string_lossy().into_owned();
    // Text that went through JSON more than once doubles every backslash each time.
    let mut v = vec![s.clone(), s.replace('\\', "/")];
    for n in 1..=4 {
        v.push(s.replace('\\', &"\\".repeat(1 << n)));
    }
    v.sort_by_key(|x| std::cmp::Reverse(x.len()));
    v.dedup();
    v
}

pub fn norm_text(text: &str, root: &Path) -> String {
    let mut out = text.to_string();
    for v in norm_variants(root) {
        out = out.replace(&v, "<ROOT>");
    }
    // The separator after the root is the platform's; a recorded fixture must not be.
    for n in [16, 8, 4, 2, 1] {
        out = out.replace(&format!("<ROOT>{}", "\\".repeat(n)), "<ROOT>/");
    }
    slashes_after_root(&out)
}

fn path_char(c: char) -> bool {
    c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '-' | '/')
}

/// The separators INSIDE a path under the root, as `/`: Python joins with the platform's, so
/// `<ROOT>/box` + `r1` is `<ROOT>/box\r1` on Windows and `<ROOT>/box/r1` elsewhere. Only a single
/// backslash between two path characters is one (`\"` and the doubled backslashes of text that went
/// through JSON are not). Twin of `_slashes_after_root` in `tools/door_reference.py`: change one,
/// change both.
fn slashes_after_root(text: &str) -> String {
    let chars: Vec<char> = text.chars().collect();
    let marker: Vec<char> = "<ROOT>".chars().collect();
    let mut out = String::with_capacity(text.len());
    let mut i = 0;
    while i < chars.len() {
        if chars[i..].starts_with(&marker) {
            let start = i + marker.len();
            out.extend(&chars[i..start]);
            let mut k = start;
            while k < chars.len() {
                let c = chars[k];
                if path_char(c) {
                    out.push(c);
                } else if c == '\\'
                    && k > start
                    && path_char(chars[k - 1])
                    && chars.get(k + 1).is_some_and(|n| path_char(*n))
                {
                    out.push('/');
                } else {
                    break;
                }
                k += 1;
            }
            i = k;
        } else {
            out.push(chars[i]);
            i += 1;
        }
    }
    out
}

fn norm_value(v: &Value, root: &Path) -> Value {
    match v {
        Value::String(s) => Value::String(norm_text(s, root)),
        Value::Array(a) => Value::Array(a.iter().map(|x| norm_value(x, root)).collect()),
        Value::Object(o) => Value::Object(
            o.iter()
                .map(|(k, x)| (k.clone(), norm_value(x, root)))
                .collect(),
        ),
        other => other.clone(),
    }
}

fn cell(v: ValueRef<'_>, root: &Path) -> String {
    match v {
        ValueRef::Null => "null".into(),
        ValueRef::Integer(i) => format!("int:{i}"),
        ValueRef::Real(f) => format!("real:{f}"),
        ValueRef::Text(t) => format!("text:{}", norm_text(&String::from_utf8_lossy(t), root)),
        ValueRef::Blob(_) => "blob".into(),
    }
}

pub fn snapshot(h: &Home) -> Value {
    snapshot_with(h, &[])
}

/// The default tables, then `extra` (a scenario's `tables_extra`), each `(table, order by)`.
pub fn snapshot_with(h: &Home, extra: &[(String, String)]) -> Value {
    let conn = Connection::open(h.db()).unwrap();
    let mut tables = Map::new();
    let wanted = TABLES
        .iter()
        .map(|(t, o)| ((*t).to_string(), (*o).to_string()))
        .chain(extra.iter().cloned());
    for (table, order) in wanted {
        // A table a scenario dropped is simply absent from the snapshot.
        let exists: bool = conn
            .query_row(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = ?",
                [&table],
                |r| r.get::<_, i64>(0),
            )
            .unwrap()
            > 0;
        if !exists {
            continue;
        }
        let mut stmt = conn
            .prepare(&format!("SELECT * FROM {table} ORDER BY {order}"))
            .unwrap();
        let names: Vec<String> = stmt.column_names().iter().map(|s| s.to_string()).collect();
        let mut rows = stmt.query([]).unwrap();
        let mut out = Vec::new();
        while let Some(row) = rows.next().unwrap() {
            out.push(Value::Array(
                names
                    .iter()
                    .enumerate()
                    .map(|(i, n)| {
                        let c = if (table.as_str(), n.as_str())
                            == ("business_canonical_events", "received_at")
                        {
                            "<volatile>".to_string()
                        } else {
                            cell(row.get_ref(i).unwrap(), &h.root)
                        };
                        json!(format!("{n}={c}"))
                    })
                    .collect(),
            ));
        }
        tables.insert(table, Value::Array(out));
    }
    let mut spool = Map::new();
    for state in ["spool", "processing", "processed", "failed"] {
        let dir = h.spool().join(state);
        let mut files = Map::new();
        if let Ok(rd) = std::fs::read_dir(&dir) {
            let mut names: Vec<_> = rd.filter_map(|e| e.ok()).map(|e| e.path()).collect();
            names.sort();
            for p in names {
                if p.is_file() && p.extension().is_some_and(|e| e == "json") {
                    let text = std::fs::read_to_string(&p).unwrap();
                    files.insert(
                        p.file_name().unwrap().to_string_lossy().into_owned(),
                        norm_value(&serde_json::from_str(&text).unwrap(), &h.root),
                    );
                }
            }
        }
        spool.insert(state.to_string(), Value::Object(files));
    }
    json!({"tables": tables, "spool": spool})
}

fn sql_param(v: &Value, root: &Path) -> rusqlite::types::Value {
    use rusqlite::types::Value as S;
    match v {
        Value::Null => S::Null,
        Value::Bool(b) => S::Integer(i64::from(*b)),
        Value::Number(n) => S::Integer(n.as_i64().expect("integer param")),
        Value::String(s) => S::Text(expand_revs(
            &s.replace("{ROOT}", &root.to_string_lossy()),
            root,
        )),
        _ => panic!("unsupported param"),
    }
}

/// `{REV:<dir>:<rev>}` is the commit git names for `rev` in `dir` under the work root.
fn expand_revs(text: &str, root: &Path) -> String {
    let mut out = String::new();
    let mut rest = text;
    while let Some(start) = rest.find("{REV:") {
        out.push_str(&rest[..start]);
        let tail = &rest[start + "{REV:".len()..];
        let end = tail.find('}').expect("a closed {REV:..}");
        let (dir, rev) = tail[..end].split_once(':').expect("{REV:dir:rev}");
        out.push_str(&rev_parse(root, dir, rev));
        rest = &tail[end + 1..];
    }
    out.push_str(rest);
    out
}

fn git(root: &Path, step: &Value) {
    let cwd = root.join(step["cwd"].as_str().unwrap_or("."));
    std::fs::create_dir_all(&cwd).unwrap();
    let mut args: Vec<String> = vec![
        "-c".into(),
        "core.autocrlf=false".into(),
        "-c".into(),
        "commit.gpgsign=false".into(),
    ];
    args.extend(
        step["args"]
            .as_array()
            .unwrap()
            .iter()
            .map(|a| a.as_str().unwrap().to_string()),
    );
    let out = hermetic::command("git")
        .args(&args)
        .current_dir(cwd)
        .env("GIT_TERMINAL_PROMPT", "0")
        .env("GIT_AUTHOR_NAME", "t")
        .env("GIT_AUTHOR_EMAIL", "t@t")
        .env("GIT_COMMITTER_NAME", "t")
        .env("GIT_COMMITTER_EMAIL", "t@t")
        .env("GIT_AUTHOR_DATE", "2030-01-01T00:00:00+0000")
        .env("GIT_COMMITTER_DATE", "2030-01-01T00:00:00+0000")
        .output()
        .expect("git");
    assert!(
        out.status.success(),
        "git {args:?}: {}",
        String::from_utf8_lossy(&out.stderr)
    );
}

/// One door, run through the port: `(documents, stderr lines, exit code)`.
pub type DoorRun = (Vec<Value>, Vec<String>, i32);

pub type DoorFn = fn(&Env, &Home, &Value) -> Result<DoorRun, DoorError>;

/// An environment on a pinned clock for a test that calls a door directly.
pub fn port_env(h: &Home) -> Env {
    pin_environment();
    Env {
        db: h.db(),
        spool_root: h.spool(),
        clock: Clock::Fixed(clock("2030-01-01T00:00:00+00:00")),
        ids: Ids::Counter(std::cell::Cell::new(1)),
        cwd: None,
    }
}

fn run_step(
    h: &Home,
    step: &Value,
    counter: &mut u128,
    door: DoorFn,
    extra: &[(String, String)],
) -> Value {
    let env = Env {
        db: h.db(),
        spool_root: h.spool(),
        clock: Clock::Fixed(clock(step["at"].as_str().unwrap())),
        ids: Ids::Counter(std::cell::Cell::new(*counter)),
        cwd: Some(h.root.join(step["cwd"].as_str().unwrap_or("src"))),
    };
    let ran = door(&env, h, step);
    if let Ids::Counter(c) = &env.ids {
        *counter = c.get();
    }
    let (docs, stderr, code) = match ran {
        Ok(r) => r,
        // Python raises where this port refuses or fails: a traceback, exit 1.
        Err(e) => (Vec::new(), vec![format!("PORT-REFUSED {e}")], 1),
    };
    json!({
        "docs": norm_value(&Value::Array(docs), &h.root),
        "stderr": stderr.iter().map(|l| norm_text(l, &h.root)).collect::<Vec<_>>(),
        "code": code,
        "snapshot": snapshot_with(h, extra),
    })
}

/// Run a scenario through the port.
pub fn rust_run(h: &Home, scenario: &Value, door: DoorFn) -> Value {
    pin_environment();
    let mut counter: u128 = 1;
    let mut results = Vec::new();
    let extra: Vec<(String, String)> = scenario["tables_extra"]
        .as_array()
        .map(|a| {
            a.iter()
                .map(|t| {
                    (
                        t[0].as_str().unwrap().to_string(),
                        t[1].as_str().unwrap().to_string(),
                    )
                })
                .collect()
        })
        .unwrap_or_default();
    for step in scenario["steps"].as_array().unwrap() {
        match step["kind"].as_str().unwrap() {
            "sql" => {
                let conn = Connection::open(h.db()).unwrap();
                conn.pragma_update(None, "foreign_keys", "ON").unwrap();
                let params: Vec<rusqlite::types::Value> = step["params"]
                    .as_array()
                    .map(|a| a.iter().map(|p| sql_param(p, &h.root)).collect())
                    .unwrap_or_default();
                conn.execute(
                    step["sql"].as_str().unwrap(),
                    rusqlite::params_from_iter(params),
                )
                .unwrap();
            }
            "write" => {
                let path = h.root.join(step["path"].as_str().unwrap());
                std::fs::create_dir_all(path.parent().unwrap()).unwrap();
                std::fs::write(path, step["text"].as_str().unwrap().as_bytes()).unwrap();
            }
            "git" => git(&h.root, step),
            "spool" => {
                let dir = h.spool().join("spool");
                std::fs::create_dir_all(&dir).unwrap();
                std::fs::write(
                    dir.join(format!("{}.json", step["name"].as_str().unwrap())),
                    step["event"].to_string(),
                )
                .unwrap();
            }
            "door" => results.push(run_step(h, step, &mut counter, door, &extra)),
            other => panic!("unknown step {other}"),
        }
    }
    json!({"steps": results})
}

pub fn new_home() -> Home {
    let dir = tempfile::tempdir().unwrap();
    let home = dir.path().join("home");
    let root = dir.path().join("work");
    std::fs::create_dir_all(home.join("state")).unwrap();
    std::fs::create_dir_all(root.join("src")).unwrap();
    // On macOS the temp directory is behind a symlink; both sides see the resolved path.
    let root = PathBuf::from(plain(&std::fs::canonicalize(&root).unwrap()));
    let home = PathBuf::from(plain(&std::fs::canonicalize(&home).unwrap()));
    let h = Home { dir, home, root };
    rust_bootstrap(&h.db());
    h
}

/// A path as text without the Windows verbatim prefix (`\\?\`) `canonicalize` adds: Python's
/// path handling and the paths it records in rows disagree with it.
fn plain(p: &Path) -> String {
    let s = p.to_str().expect("utf-8 path");
    s.strip_prefix(r"\\?\").unwrap_or(s).to_string()
}

/// Compare the port with the recorded Python reference for one scenario, step by step.
pub fn check(name: &str, scenario: &Value, door: DoorFn) {
    check_with(
        REFERENCE,
        &["docs", "stderr", "code", "snapshot"],
        name,
        scenario,
        door,
    );
}

/// `check` for the doors that only read (`tools/read_reference.py`): what they answered, with no
/// snapshot of the tables. Returns the recorded Python steps.
pub fn check_reads(name: &str, scenario: &Value, door: DoorFn) -> Vec<Value> {
    check_with(
        READ_REFERENCE,
        &["docs", "stderr", "code"],
        name,
        scenario,
        door,
    )
}

fn check_with(
    reference: &str,
    keys: &[&str],
    name: &str,
    scenario: &Value,
    door: DoorFn,
) -> Vec<Value> {
    if let Some(dir) = hermetic::input("DS_DUMP_SCENARIOS") {
        std::fs::write(
            Path::new(&dir).join(format!("{name}.json")),
            serde_json::to_vec(scenario).unwrap(),
        )
        .unwrap();
    }
    let h = new_home();
    let got = rust_run(&h, scenario, door);
    let want = golden(env!("CARGO_MANIFEST_DIR"), name, scenario, |py| {
        let (printed, _home) = run_reference(py, reference, scenario);
        serde_json::from_str(&printed)
            .unwrap_or_else(|e| panic!("reference output is JSON: {e}: {printed:.300}"))
    });
    let want_steps = want["steps"].as_array().unwrap();
    let got_steps = got["steps"].as_array().unwrap();
    assert_eq!(got_steps.len(), want_steps.len(), "{name}: step count");
    for (i, (g, w)) in got_steps.iter().zip(want_steps).enumerate() {
        for key in keys {
            assert_same(&g[*key], &w[*key], &format!("{name} step {i} {key}"));
        }
    }
    want_steps.clone()
}

/// Run a reference script on `scenario` in a fresh home and work root. Returns what it printed
/// and the home (a directory that lives as long as the returned guard), so a test can also look
/// at what the run left behind.
pub fn run_reference(
    py: &ds_golden::Python,
    reference: &str,
    scenario: &Value,
) -> (String, (tempfile::TempDir, PathBuf)) {
    let dir = tempfile::tempdir().unwrap();
    let home = std::fs::canonicalize({
        let p = dir.path().join("home");
        std::fs::create_dir_all(p.join("state")).unwrap();
        p
    })
    .unwrap();
    let root = std::fs::canonicalize({
        let p = dir.path().join("work");
        std::fs::create_dir_all(p.join("src")).unwrap();
        p
    })
    .unwrap();
    py.bootstrap(&home.join("state").join("studio.db"));
    let file = dir.path().join("scenario.json");
    std::fs::write(&file, serde_json::to_vec(scenario).unwrap()).unwrap();
    let printed = py.run(
        reference,
        &[file.to_str().unwrap(), &plain(&home), &plain(&root)],
    );
    (printed, (dir, home))
}

/// The door reference script, for a test of the script itself.
pub const DOOR_REFERENCE: &str = REFERENCE;

// ---- scenario steps the read-only parity tests share --------------------------------------

pub fn sql_step(sql: &str, params: Vec<Value>) -> Value {
    json!({"kind": "sql", "sql": sql, "params": params})
}

pub fn write_step(path: &str, text: &str) -> Value {
    json!({"kind": "write", "path": path, "text": text})
}

pub fn git_step(cwd: &str, args: &[&str]) -> Value {
    json!({"kind": "git", "cwd": cwd, "args": args})
}

/// A project (`path` may hold `{ROOT}`), and a milestone to hang work orders on.
pub fn seed_project(id: &str, path: Option<&str>) -> Vec<Value> {
    let stamp = "2029-12-01T00:00:00+00:00";
    vec![
        sql_step(
            "INSERT INTO business_projects (project_id, name, description, status, created_at, \
             updated_at, project_path) VALUES (?, ?, ?, 'active', ?, ?, ?)",
            vec![
                json!(id),
                json!(format!("Project {id}")),
                json!("What the project is for"),
                json!(stamp),
                json!(stamp),
                path.map(|p| json!(p)).unwrap_or(Value::Null),
            ],
        ),
        sql_step(
            "INSERT INTO business_milestones (milestone_id, project_id, title, description, \
             status, created_at, updated_at, order_index) VALUES (?, ?, ?, ?, 'pending', ?, ?, 1)",
            vec![
                json!(format!("m-{id}")),
                json!(id),
                json!("Milestone"),
                json!("What the milestone delivers"),
                json!(stamp),
                json!(stamp),
            ],
        ),
    ]
}

pub fn seed_work_order(id: &str, project: &str, title: &str) -> Value {
    sql_step(
        "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title, \
         status, created_at, description, work_order_type, updated_at, last_updated_at) \
         VALUES (?, ?, ?, ?, 'in_progress', ?, ?, 'feature', ?, ?)",
        vec![
            json!(id),
            json!(project),
            json!(format!("m-{project}")),
            json!(title),
            json!("2029-12-02T00:00:00+00:00"),
            json!("a work order"),
            json!("2029-12-02T00:00:00+00:00"),
            json!("2029-12-02 00:00:00"),
        ],
    )
}

/// `git init` in `dir` and one commit per message (a subject, or `subject\n\nbody`), each
/// changing `dir/f.txt` so no commit is empty. The hashes are a function of the messages.
pub fn repo_steps(dir: &str, messages: &[&str]) -> Vec<Value> {
    let mut steps = vec![git_step(dir, &["init", "-q"])];
    for (n, message) in messages.iter().enumerate() {
        steps.push(write_step(
            &format!("{dir}/f.txt"),
            &format!("version {n}\n"),
        ));
        steps.push(git_step(dir, &["add", "-A"]));
        steps.push(git_step(dir, &["commit", "-q", "-m", message]));
    }
    steps
}

/// `git rev-parse <rev>` in `dir` under the work root: how a scenario names a commit.
pub fn rev_parse(root: &Path, dir: &str, rev: &str) -> String {
    let out = hermetic::command("git")
        .args(["rev-parse", rev])
        .current_dir(root.join(dir))
        .output()
        .expect("git");
    assert!(out.status.success(), "git rev-parse {rev} in {dir}");
    String::from_utf8_lossy(&out.stdout).trim().to_string()
}
