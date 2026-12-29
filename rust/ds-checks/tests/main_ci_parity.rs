//! Parity between `core/health/main_ci.py` / `close_main.py` (the red-main read a close refuses
//! on) and `ds_checks::main_ci`.
//!
//! Each scenario scripts what `gh` and `git` answer, call by call. Python runs it with
//! `subprocess.run` replaced by the script (`tools/main_ci_reference.py`, recorded into
//! `tests/golden/main_ci.json` by `rust/tools/regen-golden.sh`); the port runs it through a stub
//! [`Subprocess`] holding the same script. What is compared is the whole document, the warning
//! text, what a close would be blocked on, the class of any exception Python lets escape, and
//! the commands asked for (arguments, working directory, limit, environment).

use std::cell::RefCell;
use std::path::{Path, PathBuf};
use std::time::Duration;

use ds_checks::main_ci::{
    main_ci_blocks_close, main_ci_status, main_ci_warning, project_repo_root, Proc, RealRunner,
    Spawn, Stream, Subprocess,
};
use ds_golden::{assert_same, golden};
use serde_json::{json, Value};

const REFERENCE: &str = include_str!("../tools/main_ci_reference.py");
const NOW: &str = "2026-12-28T12:00:00+00:00";

// ---------------------------------------------------------------------------------------
// The stub: what `subprocess.run` answers, from the scenario's script
// ---------------------------------------------------------------------------------------

struct Script {
    steps: RefCell<Vec<Value>>,
    calls: RefCell<Vec<Value>>,
    repo: PathBuf,
}

impl Script {
    fn new(script: &Value, repo: &Path) -> Script {
        let mut steps: Vec<Value> = script.as_array().cloned().unwrap_or_default();
        steps.reverse();
        Script {
            steps: RefCell::new(steps),
            calls: RefCell::new(vec![]),
            repo: repo.to_path_buf(),
        }
    }
}

fn stream(spec: Option<&Value>) -> Stream {
    match spec {
        None => Stream::Text(String::new()),
        Some(Value::Null) => Stream::Absent,
        Some(Value::String(s)) => Stream::Text(s.clone()),
        Some(_) => Stream::NonText,
    }
}

impl Subprocess for Script {
    fn run(
        &self,
        argv: &[String],
        cwd: Option<&Path>,
        timeout: Duration,
        extra_env: &[(&str, &str)],
    ) -> Result<Proc, Spawn> {
        let env = if extra_env.is_empty() {
            Value::Null
        } else {
            let get = |k: &str| {
                extra_env
                    .iter()
                    .find(|(n, _)| *n == k)
                    .map_or(Value::Null, |(_, v)| json!(v))
            };
            json!({"GH_TELEMETRY": get("GH_TELEMETRY"),
                   "GH_NO_UPDATE_NOTIFIER": get("GH_NO_UPDATE_NOTIFIER")})
        };
        self.calls.borrow_mut().push(json!({
            "argv": argv,
            "cwd": match cwd {
                None => Value::Null,
                Some(p) if p == self.repo => json!("repo"),
                Some(_) => json!("other"),
            },
            "timeout": timeout.as_secs(),
            "env": env,
        }));
        let step = self
            .steps
            .borrow_mut()
            .pop()
            .expect("the script has a step");
        match step.get("raise").and_then(Value::as_str) {
            Some("FileNotFoundError") => return Err(Spawn::NotFound),
            Some("TimeoutExpired") => return Err(Spawn::Timeout),
            Some("OSError") => return Err(Spawn::Os(step["msg"].as_str().unwrap().to_string())),
            Some(other) => panic!("unknown raise {other}"),
            None => {}
        }
        Ok(Proc {
            code: step.get("code").map_or(Some(0), Value::as_i64),
            stdout: stream(step.get("stdout")),
            stderr: stream(step.get("stderr")),
        })
    }
}

// ---------------------------------------------------------------------------------------
// The scenarios
// ---------------------------------------------------------------------------------------

fn ok(stdout: &str) -> Value {
    json!({"code": 0, "stdout": stdout})
}

fn run_json(status: &str, conclusion: Value, sha: Value, title: Value) -> String {
    json!([{"status": status, "conclusion": conclusion, "headSha": sha,
            "url": "https://github.com/o/r/actions/runs/1", "displayTitle": title}])
    .to_string()
}

fn red(sha: &str) -> Value {
    ok(&run_json(
        "completed",
        json!("failure"),
        json!(sha),
        json!("Merge #5 (x)"),
    ))
}

fn status(name: &str, script: Vec<Value>) -> Value {
    json!({"name": name, "kind": "status", "script": script})
}

fn blocks(name: &str, script: Vec<Value>, force: bool) -> Value {
    json!({"name": name, "kind": "blocks", "script": script, "force": force})
}

fn warning(name: &str, status: Value) -> Value {
    json!({"name": name, "kind": "warning", "status": status})
}

fn red_status(extra: Value) -> Value {
    let mut base = json!({"status": "failure", "red": true, "head_sha": "0123456789abcdef",
                          "title": "Merge #5", "run_url": "https://x/1", "age_seconds": 0,
                          "local_head_includes_run": null, "local_head_reason": null});
    for (k, v) in extra.as_object().unwrap() {
        base[k] = v.clone();
    }
    base
}

fn scenarios() -> Vec<Value> {
    let mut s: Vec<Value> = vec![];

    // Every way a run can read.
    s.push(status(
        "success",
        vec![ok(&run_json(
            "completed",
            json!("success"),
            json!("abc"),
            json!("T"),
        ))],
    ));
    s.push(status(
        "success_uppercase_and_null_title",
        vec![ok(&run_json(
            "COMPLETED",
            json!("SUCCESS"),
            json!("abc"),
            Value::Null,
        ))],
    ));
    for (i, conclusion) in ["failure", "timed_out", "startup_failure", "FAILURE"]
        .iter()
        .enumerate()
    {
        s.push(status(
            &format!("failure_{i}_{conclusion}_included"),
            vec![
                ok(&run_json(
                    "completed",
                    json!(conclusion),
                    json!("deadbeef01"),
                    json!("T"),
                )),
                json!({"code": 0}),
            ],
        ));
    }
    for (i, st) in [
        "queued",
        "in_progress",
        "waiting",
        "pending",
        "requested",
        "IN_PROGRESS",
    ]
    .iter()
    .enumerate()
    {
        s.push(status(
            &format!("running_{i}_{st}"),
            vec![ok(&run_json(st, json!(""), json!("abc"), json!("T")))],
        ));
    }
    s.push(status(
        "running_wins_over_a_conclusion",
        vec![ok(&run_json(
            "in_progress",
            json!("failure"),
            json!("abc"),
            json!("T"),
        ))],
    ));
    for (i, c) in [
        "cancelled",
        "skipped",
        "neutral",
        "stale",
        "action_required",
        "mystery",
        "Cancelled",
    ]
    .iter()
    .enumerate()
    {
        s.push(status(
            &format!("unknown_{i}_{c}"),
            vec![ok(&run_json(
                "completed",
                json!(c),
                json!("abc"),
                json!("T"),
            ))],
        ));
    }
    s.push(status(
        "completed_without_a_conclusion",
        vec![ok(&run_json(
            "completed",
            Value::Null,
            json!("abc"),
            json!("T"),
        ))],
    ));
    s.push(status("a_run_with_no_fields", vec![ok("[{}]")]));
    s.push(status(
        "falsy_non_string_fields_read_as_empty",
        vec![ok(
            r#"[{"status": 0, "conclusion": [], "headSha": 0, "url": 0}]"#,
        )],
    ));
    s.push(status(
        "extra_runs_are_ignored",
        vec![ok(&format!(
            "[{{\"status\":\"completed\",\"conclusion\":\"success\",\"headSha\":\"a\"}},{}]",
            r#"{"status":"completed","conclusion":"failure"}"#
        ))],
    ));
    s.push(status(
        "unicode_title_and_url",
        vec![ok(&run_json(
            "completed",
            json!("success"),
            json!("\u{e9}abc"),
            json!("\u{4e2d}\u{6587} T"),
        ))],
    ));

    // Red, and whether the failing run is in the local HEAD.
    s.push(status(
        "red_included",
        vec![red("a1b2c3d4e5f6"), json!({"code": 0})],
    ));
    s.push(status(
        "red_predates",
        vec![red("a1b2c3d4e5f6"), json!({"code": 1})],
    ));
    s.push(status(
        "red_git_declines_with_a_reason",
        vec![
            red("a1b2c3d4e5f6"),
            json!({"code": 128, "stderr": "fatal: Not a valid object name a1b2c3d4e5f6\nsecond line"}),
        ],
    ));
    s.push(status(
        "red_git_declines_long_reason",
        vec![
            red("a1b2c3d4e5f6"),
            json!({"code": 128, "stderr": format!("fatal: {}", "word ".repeat(60))}),
        ],
    ));
    s.push(status(
        "red_git_declines_without_a_reason",
        vec![red("a1b2c3d4e5f6"), json!({"code": 128, "stderr": ""})],
    ));
    s.push(status(
        "red_git_declines_blank_reason",
        vec![red("a1b2c3d4e5f6"), json!({"code": 2, "stderr": "  \n  "})],
    ));
    s.push(status(
        "red_git_exit_code_not_an_int",
        vec![red("a1b2c3d4e5f6"), json!({"code": "x", "stderr": ""})],
    ));
    s.push(status(
        "red_git_stderr_not_text",
        vec![
            red("a1b2c3d4e5f6"),
            json!({"code": 128, "stderr": {"x": 1}}),
        ],
    ));
    s.push(status(
        "red_git_not_installed",
        vec![red("a1b2c3d4e5f6"), json!({"raise": "FileNotFoundError"})],
    ));
    s.push(status(
        "red_git_timeout",
        vec![red("a1b2c3d4e5f6"), json!({"raise": "TimeoutExpired"})],
    ));
    s.push(status(
        "red_git_oserror",
        vec![
            red("a1b2c3d4e5f6"),
            json!({"raise": "OSError", "msg": "denied"}),
        ],
    ));
    s.push(status(
        "red_without_a_sha_asks_git_nothing",
        vec![ok(&run_json(
            "completed",
            json!("failure"),
            Value::Null,
            json!("T"),
        ))],
    ));
    s.push(status(
        "red_with_an_empty_sha_asks_git_nothing",
        vec![ok(&run_json(
            "completed",
            json!("failure"),
            json!(""),
            json!("T"),
        ))],
    ));
    s.push(status(
        "red_with_a_numeric_sha_is_an_exception",
        vec![ok(&run_json(
            "completed",
            json!("failure"),
            json!(5),
            json!("T"),
        ))],
    ));
    s.push(status(
        "green_with_a_sha_is_not_applicable",
        vec![ok(&run_json(
            "completed",
            json!("success"),
            json!("abc"),
            json!("T"),
        ))],
    ));
    s.push(status(
        "running_with_a_sha_is_not_applicable",
        vec![ok(&run_json(
            "queued",
            Value::Null,
            json!("abc"),
            json!("T"),
        ))],
    ));

    // Nothing to read, or nothing of the shape asked for.
    for (i, out) in [
        "[]", "", "  \n\t", "null", "{}", "0", "\"\"", "false", "0.0",
    ]
    .iter()
    .enumerate()
    {
        s.push(status(&format!("no_runs_{i}"), vec![ok(out)]));
    }
    s.push(status(
        "no_runs_stdout_absent",
        vec![json!({"code": 0, "stdout": null})],
    ));
    s.push(status(
        "stdout_not_text",
        vec![json!({"code": 0, "stdout": {"x": 1}})],
    ));
    for (i, out) in [
        r#"{"message": "Not Found"}"#,
        "42",
        "\"a string\"",
        "true",
        "3.5",
        r#"["x"]"#,
        "[1]",
        "[[]]",
        "[null]",
        r#"{"a": [1, 2]}"#,
    ]
    .iter()
    .enumerate()
    {
        s.push(status(&format!("wrong_shape_{i}"), vec![ok(out)]));
    }
    for (i, out) in [
        "{not json",
        "[1,",
        "nope",
        "[{\"a\": }]",
        "[\"\\x\"]",
        "[1] 2",
    ]
    .iter()
    .enumerate()
    {
        s.push(status(&format!("malformed_{i}"), vec![ok(out)]));
    }
    s.push(status("status_is_a_number", vec![ok(r#"[{"status": 5}]"#)]));
    s.push(status(
        "conclusion_is_a_list",
        vec![ok(r#"[{"status": "completed", "conclusion": ["x"]}]"#)],
    ));
    s.push(status(
        "other_fields_of_any_type_are_carried",
        vec![ok(
            r#"[{"status": "completed", "conclusion": "success", "headSha": [1, {"a": null}], "url": 1.5, "displayTitle": true}]"#,
        )],
    ));

    // `gh` itself failing.
    s.push(status(
        "gh_not_installed",
        vec![json!({"raise": "FileNotFoundError"})],
    ));
    s.push(status(
        "gh_times_out",
        vec![json!({"raise": "TimeoutExpired"})],
    ));
    s.push(status(
        "gh_cannot_run",
        vec![json!({"raise": "OSError", "msg": "[Errno 13] Permission denied: 'gh'"})],
    ));
    s.push(status(
        "gh_exit_code_not_an_int",
        vec![json!({"code": "1", "stdout": "[]"})],
    ));
    s.push(status(
        "gh_fails_with_stderr",
        vec![json!({"code": 1, "stderr": "\n  HTTP 403: rate limit exceeded\nsecond\n"})],
    ));
    s.push(status(
        "gh_fails_with_only_stdout",
        vec![json!({"code": 1, "stdout": "  not logged in  \nmore", "stderr": ""})],
    ));
    s.push(status(
        "gh_fails_blank_stderr_hides_stdout",
        vec![json!({"code": 1, "stdout": "visible?", "stderr": "   "})],
    ));
    s.push(status(
        "gh_fails_silently",
        vec![json!({"code": 4, "stdout": "", "stderr": ""})],
    ));
    s.push(status(
        "gh_fails_stderr_not_text",
        vec![json!({"code": 3, "stdout": "from stdout", "stderr": {"x": 1}})],
    ));
    for n in [150usize, 197, 198, 199, 200, 201, 202, 260] {
        s.push(status(
            &format!("gh_failure_reason_of_{n}_characters"),
            vec![json!({"code": 1, "stderr": format!("e{}", "ab ".repeat(n / 3 + 1)).chars().take(n).collect::<String>()})],
        ));
    }
    s.push(status(
        "gh_failure_reason_one_long_word",
        vec![json!({"code": 1, "stderr": "x".repeat(300)})],
    ));
    s.push(status(
        "gh_failure_reason_leading_space_word",
        vec![json!({"code": 1, "stderr": format!("a {}", "y".repeat(300))})],
    ));
    s.push(status(
        "gh_failure_reason_unicode",
        vec![json!({"code": 1, "stderr": "\u{e9}t\u{e9} ".repeat(80)})],
    ));
    s.push(status(
        "gh_failure_reason_crlf_and_separators",
        vec![json!({"code": 1, "stderr": "\r\nfirst\u{2028}second"})],
    ));

    // The arguments.
    s.push(
        json!({"name": "no_repository", "kind": "status", "repo": false,
                  "script": [ok("[]")]}),
    );
    s.push(
        json!({"name": "a_different_limit", "kind": "status", "limit": 3,
                  "script": [ok("[]")]}),
    );
    s.push(
        json!({"name": "red_without_a_repository", "kind": "status", "repo": false,
                  "script": [red("a1b2c3d4e5f6"), json!({"code": 0})]}),
    );

    // The warning, from a hand-made status.
    s.push(warning("warning_none", Value::Null));
    s.push(warning("warning_empty", json!({})));
    s.push(warning(
        "warning_not_red",
        json!({"red": false, "status": "success"}),
    ));
    s.push(warning(
        "warning_red_key_missing",
        json!({"status": "failure"}),
    ));
    s.push(warning("warning_minimal", json!({"red": true})));
    s.push(warning("warning_full_live", red_status(json!({}))));
    for (i, age) in [
        json!(0),
        json!(29),
        json!(30),
        json!(59),
        json!(119),
        json!(120),
        json!(121),
        json!(3599),
        json!(3600),
        json!(86400),
        json!(-5),
        json!("75"),
        json!(" 130 "),
        json!("abc"),
        json!(null),
        json!(true),
        json!(150.9),
        json!([]),
    ]
    .into_iter()
    .enumerate()
    {
        s.push(warning(
            &format!("warning_age_{i}"),
            red_status(json!({"age_seconds": age})),
        ));
    }
    s.push(warning(
        "warning_includes_true",
        red_status(json!({"local_head_includes_run": true, "local_head_reason": "ignored"})),
    ));
    s.push(warning(
        "warning_includes_false",
        red_status(json!({"local_head_includes_run": false})),
    ));
    for (i, reason) in [
        json!("shallow clone"),
        json!("not applicable"),
        json!(""),
        json!(5),
        json!(null),
    ]
    .into_iter()
    .enumerate()
    {
        s.push(warning(
            &format!("warning_unknown_reason_{i}"),
            red_status(json!({"local_head_reason": reason})),
        ));
    }
    s.push(warning(
        "warning_includes_not_a_bool",
        red_status(json!({"local_head_includes_run": 1, "local_head_reason": "r"})),
    ));
    s.push(warning(
        "warning_long_title",
        red_status(json!({"title": format!("  {}  ", "t".repeat(90))})),
    ));
    s.push(warning(
        "warning_unicode_title_and_sha",
        red_status(json!({"title": "\u{4e2d}".repeat(80), "head_sha": "\u{e9}".repeat(12)})),
    ));
    s.push(warning(
        "warning_blank_title",
        red_status(json!({"title": "   "})),
    ));
    s.push(warning(
        "warning_no_title_no_url_no_sha",
        json!({"red": true, "title": null, "run_url": null, "head_sha": null}),
    ));
    s.push(warning(
        "warning_short_sha",
        red_status(json!({"head_sha": "abc"})),
    ));
    s.push(warning(
        "warning_numeric_sha",
        red_status(json!({"head_sha": 5})),
    ));
    s.push(warning(
        "warning_numeric_title",
        red_status(json!({"title": 7})),
    ));
    s.push(json!({"name": "chain_red_included", "kind": "chain",
                  "script": [red("a1b2c3d4e5f6"), json!({"code": 0})]}));
    s.push(json!({"name": "chain_red_predates", "kind": "chain",
                  "script": [red("a1b2c3d4e5f6"), json!({"code": 1})]}));
    s.push(json!({"name": "chain_red_unknown", "kind": "chain",
                  "script": [red("a1b2c3d4e5f6"), json!({"code": 128, "stderr": "fatal: bad object"})]}));
    s.push(json!({"name": "chain_green", "kind": "chain",
                  "script": [ok(&run_json("completed", json!("success"), json!("abc"), json!("T")))]}));
    s.push(json!({"name": "chain_unknown", "kind": "chain",
                  "script": [json!({"raise": "FileNotFoundError"})]}));

    // What a close is blocked on.
    s.push(blocks(
        "blocks_on_a_known_failure",
        vec![red("a1b2c3d4e5f6"), json!({"code": 0})],
        false,
    ));
    s.push(blocks(
        "blocks_on_timed_out",
        vec![
            ok(&run_json(
                "completed",
                json!("timed_out"),
                json!("a1b2c3d4e5f6"),
                json!("T"),
            )),
            json!({"code": 1}),
        ],
        false,
    ));
    s.push(blocks("force_bypasses_a_failure", vec![], true));
    s.push(blocks(
        "success_does_not_block",
        vec![ok(&run_json(
            "completed",
            json!("success"),
            json!("abc"),
            json!("T"),
        ))],
        false,
    ));
    s.push(blocks(
        "running_does_not_block",
        vec![ok(&run_json(
            "in_progress",
            Value::Null,
            json!("abc"),
            json!("T"),
        ))],
        false,
    ));
    s.push(blocks(
        "cancelled_does_not_block",
        vec![ok(&run_json(
            "completed",
            json!("cancelled"),
            json!("abc"),
            json!("T"),
        ))],
        false,
    ));
    s.push(blocks(
        "no_gh_does_not_block",
        vec![json!({"raise": "FileNotFoundError"})],
        false,
    ));
    s.push(blocks(
        "gh_timeout_does_not_block",
        vec![json!({"raise": "TimeoutExpired"})],
        false,
    ));
    s.push(blocks("no_runs_does_not_block", vec![ok("[]")], false));
    s.push(blocks(
        "wrong_shape_does_not_block",
        vec![ok(r#"{"message":"Not Found"}"#)],
        false,
    ));
    s.push(blocks(
        "an_exception_does_not_block",
        vec![ok(r#"[{"status": 5}]"#)],
        false,
    ));
    s.push(blocks(
        "an_exception_in_the_sha_probe_does_not_block",
        vec![ok(&run_json(
            "completed",
            json!("failure"),
            json!(5),
            json!("T"),
        ))],
        false,
    ));

    // The checkout a project's work lands in.
    for (name, project, db) in [
        ("repo_root_checkout", json!("p_git"), "db"),
        ("repo_root_worktree_git_file", json!("p_gitfile"), "db"),
        ("repo_root_not_a_checkout", json!("p_nogit"), "db"),
        ("repo_root_path_missing", json!("p_gone"), "db"),
        ("repo_root_empty_path", json!("p_empty"), "db"),
        ("repo_root_null_path", json!("p_null"), "db"),
        ("repo_root_unknown_project", json!("p_absent"), "db"),
        ("repo_root_empty_project_id", json!(""), "db"),
        ("repo_root_no_project_id", Value::Null, "db"),
        ("repo_root_table_missing", json!("p_git"), "empty"),
        ("repo_root_database_missing", json!("p_git"), "missing"),
        ("repo_root_no_database", json!("p_git"), "none"),
    ] {
        s.push(json!({"name": name, "kind": "repo_root", "project": project, "db": db}));
    }
    s
}

// ---------------------------------------------------------------------------------------
// The fixture directory the repo_root scenarios read
// ---------------------------------------------------------------------------------------

fn fixture_root(root: &Path) {
    std::fs::create_dir_all(root.join("with_git").join(".git")).unwrap();
    std::fs::create_dir_all(root.join("with_git_file")).unwrap();
    std::fs::write(
        root.join("with_git_file").join(".git"),
        "gitdir: elsewhere\n",
    )
    .unwrap();
    std::fs::create_dir_all(root.join("without_git")).unwrap();
    let conn = rusqlite::Connection::open(root.join("authority.db")).unwrap();
    conn.execute_batch(
        "CREATE TABLE business_projects (project_id TEXT PRIMARY KEY, project_path TEXT);",
    )
    .unwrap();
    let path = |name: &str| root.join(name).to_str().unwrap().to_string();
    for (id, p) in [
        ("p_git", Some(path("with_git"))),
        ("p_gitfile", Some(path("with_git_file"))),
        ("p_nogit", Some(path("without_git"))),
        ("p_gone", Some(path("does_not_exist"))),
        ("p_empty", Some(String::new())),
        ("p_null", None),
    ] {
        conn.execute(
            "INSERT INTO business_projects (project_id, project_path) VALUES (?, ?)",
            rusqlite::params![id, p],
        )
        .unwrap();
    }
    drop(conn);
    // A database with a header but not the table.
    let conn = rusqlite::Connection::open(root.join("empty.db")).unwrap();
    conn.execute_batch("CREATE TABLE unrelated (x INTEGER);")
        .unwrap();
}

// ---------------------------------------------------------------------------------------
// The port, run the way the reference runs a scenario
// ---------------------------------------------------------------------------------------

fn rust_run(scn: &Value, root: &Path) -> Value {
    let repo = PathBuf::from("/work/repo");
    let kind = scn["kind"].as_str().unwrap();
    let script = Script::new(&scn["script"], &repo);
    let repo_arg = if scn["repo"].as_bool().unwrap_or(true) {
        Some(repo.as_path())
    } else {
        None
    };
    let mut out = json!({"name": scn["name"], "raised": null});
    let raised = |e: ds_checks::main_ci::Raised| json!(e.class);
    match kind {
        "status" => {
            let limit = scn["limit"].as_u64().unwrap_or(5) as u32;
            match main_ci_status(&script, repo_arg, limit, NOW) {
                Ok(doc) => out["doc"] = Value::Object(doc),
                Err(e) => {
                    out["raised"] = raised(e);
                    out["doc"] = Value::Null;
                }
            }
        }
        "warning" => match main_ci_warning(Some(&scn["status"])) {
            Ok(w) => out["warning"] = w.map_or(Value::Null, Value::String),
            Err(e) => {
                out["raised"] = raised(e);
                out["warning"] = Value::Null;
            }
        },
        "chain" => {
            let result = main_ci_status(&script, repo_arg, 5, NOW)
                .and_then(|doc| main_ci_warning(Some(&Value::Object(doc))));
            match result {
                Ok(w) => out["warning"] = w.map_or(Value::Null, Value::String),
                Err(e) => {
                    out["raised"] = raised(e);
                    out["warning"] = Value::Null;
                }
            }
        }
        "blocks" => {
            let blocked =
                main_ci_blocks_close(&script, &repo, scn["force"].as_bool().unwrap(), NOW);
            out["blocked"] = blocked.map_or(Value::Null, Value::Object);
        }
        "repo_root" => {
            let db = match scn["db"].as_str().unwrap() {
                "db" => Some(root.join("authority.db")),
                "empty" => Some(root.join("empty.db")),
                "missing" => Some(root.join("missing.db")),
                _ => None,
            };
            let found = project_repo_root(db.as_deref(), scn["project"].as_str());
            out["path"] = found.map_or(Value::Null, |p| {
                json!(p
                    .strip_prefix(root)
                    .unwrap()
                    .to_str()
                    .unwrap()
                    .replace('\\', "/"))
            });
        }
        other => panic!("unknown kind {other}"),
    }
    out["calls"] = Value::Array(script.calls.borrow().clone());
    out
}

#[test]
fn main_ci_matches_python() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path().to_path_buf();
    fixture_root(&root);
    let scn = Value::Array(scenarios());

    let want = golden(env!("CARGO_MANIFEST_DIR"), "main_ci", &scn, |py| {
        let file = root.join("scenarios.json");
        std::fs::write(&file, serde_json::to_vec(&scn).unwrap()).unwrap();
        let printed = py.run(REFERENCE, &[file.to_str().unwrap(), root.to_str().unwrap()]);
        serde_json::from_str(&printed)
            .unwrap_or_else(|e| panic!("reference output is JSON: {e}: {printed:.300}"))
    });
    let want = want.as_array().unwrap();
    let list = scn.as_array().unwrap();
    assert_eq!(want.len(), list.len(), "scenario count");
    for (s, w) in list.iter().zip(want) {
        let name = s["name"].as_str().unwrap();
        let got = rust_run(s, &root);
        assert_same(&got, w, name);
    }

    // A guard on the scenario list itself: dropping the failing or the unknown cases would
    // leave the comparison green and say nothing about them.
    let seen: std::collections::BTreeSet<&str> = want
        .iter()
        .filter_map(|r| r["doc"]["status"].as_str())
        .collect();
    assert_eq!(
        seen.into_iter().collect::<Vec<_>>(),
        ["failure", "running", "success", "unknown"]
    );
}

// ---------------------------------------------------------------------------------------
// The real runner
// ---------------------------------------------------------------------------------------

/// The real runner, asked for a `gh` that is not on this machine: whatever the machine has
/// under that name, the answer a missing program gets.
struct NoGh;

/// The real runner, in a process that no longer holds the developer's `DS_*`, `GIT_*` or
/// `CLAUDE*` variables: the commands it starts inherit the process environment.
fn real_runner() -> RealRunner {
    ds_golden::hermetic::scrub_process();
    RealRunner
}

impl Subprocess for NoGh {
    fn run(
        &self,
        argv: &[String],
        cwd: Option<&Path>,
        timeout: Duration,
        extra_env: &[(&str, &str)],
    ) -> Result<Proc, Spawn> {
        assert_eq!(argv[0], "gh");
        let mut argv = argv.to_vec();
        argv[0] = "ds-no-such-gh-anywhere".to_string();
        real_runner().run(&argv, cwd, timeout, extra_env)
    }
}

#[test]
fn without_gh_installed_the_status_is_unknown_for_that_reason() {
    let doc = main_ci_status(&NoGh, None, 5, NOW).unwrap();
    assert_eq!(doc["status"], "unknown");
    assert_eq!(doc["reason"], "gh CLI not installed");
    assert_eq!(doc["red"], false);
    assert!(main_ci_blocks_close(&NoGh, Path::new("."), false, NOW).is_none());
}

/// The test binary is its own child process: these two tests do something only when the
/// parent asks.
#[test]
fn child_that_sleeps() {
    if std::env::var("DS_MAIN_CI_CHILD").as_deref() == Ok("sleep") {
        std::thread::sleep(Duration::from_secs(30));
    }
}

#[test]
fn child_that_answers() {
    if std::env::var("DS_MAIN_CI_CHILD").as_deref() == Ok("answer") {
        println!("caf\u{e9}\r\nline two");
        eprintln!("to stderr");
        std::process::exit(7);
    }
}

fn child(mode: &str, limit: Duration) -> Result<Proc, Spawn> {
    let exe = std::env::current_exe().unwrap();
    let name = if mode == "sleep" {
        "child_that_sleeps"
    } else {
        "child_that_answers"
    };
    let argv = vec![
        exe.to_str().unwrap().to_string(),
        name.to_string(),
        "--exact".to_string(),
        "--nocapture".to_string(),
    ];
    real_runner().run(&argv, None, limit, &[("DS_MAIN_CI_CHILD", mode)])
}

#[test]
fn the_real_runner_decodes_output_and_reports_the_exit_code() {
    let got = child("answer", Duration::from_secs(60)).unwrap();
    assert_eq!(got.code, Some(7));
    let Stream::Text(out) = got.stdout else {
        panic!("stdout is text")
    };
    assert!(out.contains("caf\u{e9}\nline two"), "{out:?}");
    let Stream::Text(err) = got.stderr else {
        panic!("stderr is text")
    };
    assert!(err.contains("to stderr"), "{err:?}");
}

#[test]
fn the_real_runner_kills_a_command_that_outlives_its_limit() {
    let started = std::time::Instant::now();
    assert_eq!(child("sleep", Duration::from_secs(1)), Err(Spawn::Timeout));
    assert!(started.elapsed() < Duration::from_secs(20));
}

#[test]
fn a_program_that_does_not_exist_is_not_found() {
    let argv = vec!["ds-no-such-program-anywhere".to_string()];
    assert_eq!(
        real_runner().run(&argv, None, Duration::from_secs(5), &[]),
        Err(Spawn::NotFound)
    );
}
