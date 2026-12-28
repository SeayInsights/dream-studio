//! Is `main` green? The post-merge CI read a work-order close depends on.
//!
//! A port of `core/health/main_ci.py` (`main_ci_status`, `main_ci_warning`, `_gh_json`,
//! `_local_head_includes`, `_clip`, `_age_phrase`) and of the three helpers `close_main.py`
//! builds the close refusal from (`project_repo_root`, `main_ci_blocks_close`).
//!
//! Everything that leaves the process (`gh run list`, `git merge-base --is-ancestor`) goes
//! through the [`Subprocess`] trait, so the logic above it (the status table, the unknown
//! reasons, the shape guards, the warning text) is a pure function of what the commands answered
//! and a test can script the answers. [`RealRunner`] is the real thing, with `subprocess.run`'s
//! contract: a wall-clock limit, text-mode decoding, and the three ways a command can fail to
//! start.
//!
//! # What is not ported
//!
//! - The opt-in read-through cache (`_read_cache`, `_write_cache`, `clear_main_ci_cache`):
//!   `ds doctor` and `ds project state` ask for it, a close never does (it reads live, on
//!   purpose), so [`main_ci_status`] is the live read only, as `max_age_seconds=0` is in Python.
//! - The clock: `as_of` is an argument (`datetime.now(UTC).isoformat()` in Python).
//!
//! # Where Python raises
//!
//! Python's reader is documented to turn every unusable reply into `unknown` with a reason, but
//! a few replies still raise (`.lower()` on a JSON number where a string was expected, a
//! non-string sha handed to `subprocess.run`). Those are [`Raised`] here, and
//! [`main_ci_blocks_close`] treats them as Python's caller does: unknown, which does not block.

use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use ds_authority::pyjson::{self, LoadError, PyJson};
use ds_authority::pytext;
use rusqlite::types::Value as Sql;
use rusqlite::{Connection, OpenFlags};
use serde_json::{Map, Value};

/// `_WORKFLOW`.
pub const WORKFLOW: &str = "Full CI";
/// `_BRANCH`.
pub const BRANCH: &str = "main";
/// `_TIMEOUT`: seconds `gh` is given.
pub const GH_TIMEOUT: Duration = Duration::from_secs(25);
/// The seconds `git merge-base` is given.
pub const GIT_TIMEOUT: Duration = Duration::from_secs(10);

/// An exception Python's reader lets escape. The message is for a human; the class is what a
/// caller (and the parity test) reads.
#[derive(Debug, Clone, PartialEq)]
pub struct Raised {
    pub class: &'static str,
    pub message: String,
}

impl std::fmt::Display for Raised {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}: {}", self.class, self.message)
    }
}

type Result<T> = std::result::Result<T, Raised>;

fn raised<T>(class: &'static str, message: impl Into<String>) -> Result<T> {
    Err(Raised {
        class,
        message: message.into(),
    })
}

// ---------------------------------------------------------------------------------------
// The subprocess seam
// ---------------------------------------------------------------------------------------

/// One captured stream of a finished command, as Python's `result.stdout` can be: text, absent
/// (`None`), or something that is not text (what a test double that patches `subprocess.run`
/// hands back, and what the reader guards against).
#[derive(Debug, Clone, PartialEq)]
pub enum Stream {
    Text(String),
    Absent,
    NonText,
}

impl Stream {
    /// `_text(value)`: the text, or `""`.
    fn text(&self) -> &str {
        match self {
            Stream::Text(s) => s,
            _ => "",
        }
    }
}

/// What `subprocess.run` returns. `code` is `None` where Python's `returncode` is not an int.
#[derive(Debug, Clone, PartialEq)]
pub struct Proc {
    pub code: Option<i64>,
    pub stdout: Stream,
    pub stderr: Stream,
}

/// Why a command did not run to completion.
#[derive(Debug, Clone, PartialEq)]
pub enum Spawn {
    /// `FileNotFoundError`: no such program (or working directory).
    NotFound,
    /// `subprocess.TimeoutExpired`.
    Timeout,
    /// Any other `OSError`, carrying `str(exc)`.
    Os(String),
}

/// `subprocess.run(argv, cwd=..., env=os.environ + extra_env, capture_output=True, text=True,
/// encoding="utf-8", errors="replace", timeout=...)`.
pub trait Subprocess {
    fn run(
        &self,
        argv: &[String],
        cwd: Option<&Path>,
        timeout: Duration,
        extra_env: &[(&str, &str)],
    ) -> std::result::Result<Proc, Spawn>;
}

/// The real subprocess runner.
#[derive(Default)]
pub struct RealRunner;

/// Text-mode decoding: UTF-8 with replacement, universal newlines.
fn decode(bytes: Vec<u8>) -> String {
    String::from_utf8_lossy(&bytes)
        .replace("\r\n", "\n")
        .replace('\r', "\n")
}

impl Subprocess for RealRunner {
    fn run(
        &self,
        argv: &[String],
        cwd: Option<&Path>,
        timeout: Duration,
        extra_env: &[(&str, &str)],
    ) -> std::result::Result<Proc, Spawn> {
        let (program, args) = argv.split_first().expect("a command");
        let mut cmd = Command::new(program);
        cmd.args(args)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        for (k, v) in extra_env {
            cmd.env(k, v);
        }
        if let Some(dir) = cwd {
            cmd.current_dir(dir);
        }
        let mut child = cmd.spawn().map_err(|e| {
            if e.kind() == std::io::ErrorKind::NotFound {
                Spawn::NotFound
            } else {
                Spawn::Os(e.to_string())
            }
        })?;
        let mut out_pipe = child.stdout.take().expect("piped");
        let mut err_pipe = child.stderr.take().expect("piped");
        let out_reader = std::thread::spawn(move || {
            let mut b = Vec::new();
            let _ = out_pipe.read_to_end(&mut b);
            b
        });
        let err_reader = std::thread::spawn(move || {
            let mut b = Vec::new();
            let _ = err_pipe.read_to_end(&mut b);
            b
        });
        let deadline = Instant::now() + timeout;
        let status = loop {
            match child.try_wait() {
                Ok(Some(s)) => break s,
                Ok(None) => {
                    if Instant::now() >= deadline {
                        let _ = child.kill();
                        let _ = child.wait();
                        return Err(Spawn::Timeout);
                    }
                    std::thread::sleep(Duration::from_millis(5));
                }
                Err(e) => return Err(Spawn::Os(e.to_string())),
            }
        };
        Ok(Proc {
            code: Some(i64::from(status.code().unwrap_or(-1))),
            stdout: Stream::Text(decode(out_reader.join().unwrap_or_default())),
            stderr: Stream::Text(decode(err_reader.join().unwrap_or_default())),
        })
    }
}

// ---------------------------------------------------------------------------------------
// Small Python behaviours
// ---------------------------------------------------------------------------------------

/// `_clip`: `text` cut to at most `limit` characters at a word boundary, marked when cut.
pub fn clip(text: &str, limit: usize) -> String {
    if text.chars().count() <= limit {
        return text.to_string();
    }
    let head: String = text.chars().take(limit - 3).collect();
    // `text[:limit - 3].rsplit(" ", 1)[0] or text[:limit - 3]`
    let word = head
        .rsplit_once(' ')
        .map_or(head.as_str(), |(left, _)| left);
    let cut = if word.is_empty() { head.as_str() } else { word };
    format!("{}...", cut.trim_end_matches(pytext::is_space))
}

fn py_type_name(v: &PyJson) -> &'static str {
    match v {
        PyJson::Null => "NoneType",
        PyJson::Bool(_) => "bool",
        PyJson::Int(_) => "int",
        PyJson::Float(_) => "float",
        PyJson::Str(_) => "str",
        PyJson::List(_) => "list",
        PyJson::Dict(_) => "dict",
    }
}

fn to_value(p: &PyJson) -> Result<Value> {
    Ok(match p {
        PyJson::Null => Value::Null,
        PyJson::Bool(b) => Value::Bool(*b),
        PyJson::Int(d) => match d.parse::<i64>() {
            Ok(i) => Value::from(i),
            Err(_) => match d.parse::<u64>() {
                Ok(u) => Value::from(u),
                Err(_) => return raised("Unsupported", "an integer too large to carry as JSON"),
            },
        },
        PyJson::Float(f) => match serde_json::Number::from_f64(*f) {
            Some(n) => Value::Number(n),
            None => return raised("Unsupported", "NaN or Infinity cannot be carried as JSON"),
        },
        PyJson::Str(s) => Value::String(s.clone()),
        PyJson::List(items) => Value::Array(items.iter().map(to_value).collect::<Result<_>>()?),
        PyJson::Dict(items) => {
            let mut m = Map::new();
            for (k, v) in items {
                m.insert(k.clone(), to_value(v)?);
            }
            Value::Object(m)
        }
    })
}

/// Python truthiness of a JSON value.
pub fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().is_none_or(|f| f != 0.0),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// `(value or "").lower()` where Python raises `AttributeError` for anything but text.
fn lower_or_empty(v: Option<&PyJson>, what: &'static str) -> Result<String> {
    match v {
        None => Ok(String::new()),
        Some(p) if !p.truthy() => Ok(String::new()),
        Some(PyJson::Str(s)) => Ok(s.to_lowercase()),
        Some(other) => raised(
            "AttributeError",
            format!(
                "'{}' object has no attribute 'lower' (the {what} field)",
                py_type_name(other)
            ),
        ),
    }
}

// ---------------------------------------------------------------------------------------
// gh and git
// ---------------------------------------------------------------------------------------

/// `_gh_json`: run `gh` expecting JSON. `(parsed, error)`.
fn gh_json(
    runner: &dyn Subprocess,
    args: &[&str],
    cwd: Option<&Path>,
) -> Result<(Option<PyJson>, Option<String>)> {
    let mut argv = vec!["gh".to_string()];
    argv.extend(args.iter().map(|a| a.to_string()));
    let env = [("GH_TELEMETRY", "0"), ("GH_NO_UPDATE_NOTIFIER", "1")];
    let result = match runner.run(&argv, cwd, GH_TIMEOUT, &env) {
        Ok(p) => p,
        Err(Spawn::NotFound) => return Ok((None, Some("gh CLI not installed".into()))),
        Err(Spawn::Timeout) => {
            return Ok((
                None,
                Some(format!("gh timed out after {}s", GH_TIMEOUT.as_secs())),
            ))
        }
        Err(Spawn::Os(e)) => return Ok((None, Some(format!("gh could not run: {e}")))),
    };
    let Some(code) = result.code else {
        return Ok((None, Some("gh returned no usable exit status".into())));
    };
    if code != 0 {
        // `(_text(stderr) or _text(stdout)).strip().splitlines()`: a blank stderr is still
        // the one that was chosen.
        let chosen = if result.stderr.text().is_empty() {
            result.stdout.text()
        } else {
            result.stderr.text()
        };
        let lines = pytext::splitlines(pytext::strip(chosen));
        let reason = match lines.first() {
            Some(first) => clip(first, 200),
            None => format!("gh exited {code}"),
        };
        return Ok((None, Some(reason)));
    }
    let raw = result.stdout.text();
    if pytext::strip(raw).is_empty() {
        // No text at all is a real answer ("no runs yet"), not a parse failure.
        if result.stdout == Stream::NonText {
            return Ok((None, Some("gh returned non-text output".into())));
        }
        return Ok((Some(PyJson::List(vec![])), None));
    }
    match pyjson::loads(raw) {
        Ok(v) => Ok((Some(v), None)),
        Err(LoadError::Decode(e)) => Ok((None, Some(format!("gh returned non-JSON: {e}")))),
        Err(LoadError::Unsupported(why)) => raised("Unsupported", why),
    }
}

/// `_local_head_includes`: does the local HEAD contain `run_sha`? `(answer, reason)`.
fn local_head_includes(
    runner: &dyn Subprocess,
    run_sha: &PyJson,
    repo_root: Option<&Path>,
) -> Result<(Option<bool>, Option<String>)> {
    if !run_sha.truthy() {
        return Ok((None, Some("run sha unknown".into())));
    }
    let PyJson::Str(sha) = run_sha else {
        return raised(
            "TypeError",
            format!(
                "expected str, bytes or os.PathLike object, not {}",
                py_type_name(run_sha)
            ),
        );
    };
    let argv: Vec<String> = ["git", "merge-base", "--is-ancestor", sha.as_str(), "HEAD"]
        .iter()
        .map(|s| s.to_string())
        .collect();
    let probe = match runner.run(&argv, repo_root, GIT_TIMEOUT, &[]) {
        Ok(p) => p,
        Err(Spawn::NotFound) => return Ok((None, Some("git not installed".into()))),
        Err(Spawn::Timeout) => return Ok((None, Some("git merge-base timed out".into()))),
        Err(Spawn::Os(e)) => return Ok((None, Some(format!("git could not run: {e}")))),
    };
    match probe.code {
        Some(0) => return Ok((Some(true), None)),
        Some(1) => return Ok((Some(false), None)),
        _ => {}
    }
    // Any other exit is git declining to answer, not evidence either way.
    let lines = pytext::splitlines(pytext::strip(probe.stderr.text()));
    let reason = match lines.first() {
        Some(first) => clip(first, 160),
        None => match probe.code {
            Some(c) => format!("git merge-base exited {c}"),
            None => "git merge-base exited None".to_string(),
        },
    };
    Ok((None, Some(reason)))
}

// ---------------------------------------------------------------------------------------
// The status
// ---------------------------------------------------------------------------------------

fn unknown_payload(reason: String) -> Vec<(&'static str, Value)> {
    vec![
        ("status", Value::String("unknown".into())),
        ("conclusion", Value::Null),
        ("head_sha", Value::Null),
        ("run_url", Value::Null),
        ("title", Value::Null),
        ("red", Value::Bool(false)),
        ("reason", Value::String(reason)),
    ]
}

/// `main_ci_status(repo_root=..., limit=..., max_age_seconds=0)`: the latest `Full CI`
/// conclusion for `main`, as a document in Python's key order:
/// `status, conclusion, head_sha, run_url, title, red, reason, as_of, age_seconds,
/// local_head_includes_run, local_head_reason`.
///
/// `red` is False when the status is unknown: an unreadable signal is reported as unreadable,
/// never as a failure (nor as a pass). `now` is `datetime.now(UTC).isoformat()`.
pub fn main_ci_status(
    runner: &dyn Subprocess,
    repo_root: Option<&Path>,
    limit: u32,
    now: &str,
) -> Result<Map<String, Value>> {
    let limit = limit.to_string();
    let (runs, error) = gh_json(
        runner,
        &[
            "run",
            "list",
            "--branch",
            BRANCH,
            "--workflow",
            WORKFLOW,
            "--limit",
            &limit,
            "--json",
            "conclusion,status,headSha,url,displayTitle",
        ],
        repo_root,
    )?;

    // `_finish`: one exit path, so every result is stamped identically. `head_sha` rides along
    // as the parsed value because the "is it mine" probe needs it as Python sees it.
    let finish =
        |payload: Vec<(&'static str, Value)>, head_sha: &PyJson| -> Result<Map<String, Value>> {
            let mut doc = Map::new();
            for (k, v) in payload {
                doc.insert(k.to_string(), v);
            }
            doc.insert("as_of".into(), Value::String(now.to_string()));
            doc.insert("age_seconds".into(), Value::from(0));
            let red = doc.get("red") == Some(&Value::Bool(true));
            let (includes, why) = if red && head_sha.truthy() {
                local_head_includes(runner, head_sha, repo_root)?
            } else {
                // `None, None if not payload.get("head_sha") else "not applicable"`
                (
                    None,
                    head_sha.truthy().then(|| "not applicable".to_string()),
                )
            };
            doc.insert(
                "local_head_includes_run".into(),
                includes.map_or(Value::Null, Value::Bool),
            );
            doc.insert(
                "local_head_reason".into(),
                why.map_or(Value::Null, Value::String),
            );
            Ok(doc)
        };

    if let Some(error) = error {
        return finish(unknown_payload(error), &PyJson::Null);
    }
    let runs = runs.expect("no error means a value");
    if !runs.truthy() {
        return finish(
            unknown_payload(format!("no {WORKFLOW} runs found for {BRANCH}")),
            &PyJson::Null,
        );
    }
    // Valid JSON is not the shape we asked for: gh can exit 0 with an API error object.
    let latest = match &runs {
        PyJson::List(items) => items.first(),
        _ => None,
    };
    let Some(latest @ PyJson::Dict(_)) = latest else {
        return finish(
            unknown_payload(format!(
                "gh returned JSON that is not a list of {WORKFLOW} runs ({})",
                py_type_name(&runs)
            )),
            &PyJson::Null,
        );
    };
    let raw_status = lower_or_empty(latest.get("status"), "status")?;
    let conclusion = lower_or_empty(latest.get("conclusion"), "conclusion")?;
    let conclusion = (!conclusion.is_empty()).then_some(conclusion);
    let status = if ["queued", "in_progress", "waiting", "pending", "requested"]
        .contains(&raw_status.as_str())
    {
        "running"
    } else if conclusion.as_deref() == Some("success") {
        "success"
    } else if matches!(
        conclusion.as_deref(),
        Some("failure" | "timed_out" | "startup_failure")
    ) {
        "failure"
    } else {
        // cancelled, skipped, neutral, stale, action_required and anything else: not a pass
        // and not a defect, so say so rather than guessing either way.
        "unknown"
    };
    let head_sha = latest.get("headSha").cloned().unwrap_or(PyJson::Null);
    let field = |k: &str| -> Result<Value> { latest.get(k).map_or(Ok(Value::Null), to_value) };
    let reason = if matches!(status, "success" | "failure" | "running") {
        Value::Null
    } else {
        conclusion.clone().map_or(Value::Null, Value::String)
    };
    finish(
        vec![
            ("status", Value::String(status.into())),
            (
                "conclusion",
                conclusion.clone().map_or(Value::Null, Value::String),
            ),
            ("head_sha", to_value(&head_sha)?),
            ("run_url", field("url")?),
            ("title", field("displayTitle")?),
            ("red", Value::Bool(status == "failure")),
            ("reason", reason),
        ],
        &head_sha,
    )
}

/// `_age_phrase`: how old a cached status is, empty for a live read.
fn age_phrase(age_seconds: i64) -> String {
    if age_seconds < 30 {
        String::new()
    } else if age_seconds < 120 {
        " (cached, under 2 min old)".to_string()
    } else {
        format!(" (cached, {} min old)", age_seconds.div_euclid(60))
    }
}

/// `(status.get(key) or "")` for a field Python then uses as text. `class` is what Python
/// raises for a truthy value that is not text (`[:8]` on an int is a `TypeError`, `.strip()` is
/// an `AttributeError`); an empty `class` is a field that is only formatted, where any value
/// reads.
fn text_field(status: &Map<String, Value>, key: &str, class: &'static str) -> Result<String> {
    match status.get(key) {
        None => Ok(String::new()),
        Some(v) if !truthy(v) => Ok(String::new()),
        Some(Value::String(s)) => Ok(s.clone()),
        Some(other) if class.is_empty() => match other {
            Value::Number(n) if n.is_f64() => Ok(pytext::repr_float(n.as_f64().expect("a float"))),
            Value::Number(n) => Ok(n.to_string()),
            Value::Bool(_) => Ok("True".to_string()),
            _ => raised(
                "Unsupported",
                format!("the {key} field is a list or an object"),
            ),
        },
        Some(other) => raised(class, format!("the {key} field is not text: {other}")),
    }
}

/// `int(status.get("age_seconds") or 0)`, with `TypeError`/`ValueError` read as 0.
fn age_of(status: &Map<String, Value>) -> i64 {
    match status.get("age_seconds") {
        Some(Value::Number(n)) if truthy(&Value::Number(n.clone())) => n
            .as_i64()
            .or_else(|| n.as_f64().map(|f| f.trunc() as i64))
            .unwrap_or(0),
        Some(Value::Bool(true)) => 1,
        Some(Value::String(s)) => pytext::strip(s).parse::<i64>().unwrap_or(0),
        _ => 0,
    }
}

/// `main_ci_warning`: the one-line operator-facing warning for a red `main`, else `None`.
///
/// Only a DEFINITE failure warns: `running` and `unknown` are not defects. A cached status says
/// so, with its age, and the warning says whether the failing run is in the local HEAD.
pub fn main_ci_warning(status: Option<&Value>) -> Result<Option<String>> {
    let Some(Value::Object(status)) = status else {
        return Ok(None);
    };
    if status.is_empty() || !status.get("red").is_some_and(truthy) {
        return Ok(None);
    }
    let sha: String = text_field(status, "head_sha", "TypeError")?
        .chars()
        .take(8)
        .collect();
    let title = text_field(status, "title", "AttributeError")?;
    let title = pytext::strip(&title);
    let url = text_field(status, "run_url", "")?;
    let age = age_of(status);
    let whose = match status.get("local_head_includes_run") {
        Some(Value::Bool(true)) => {
            " That run INCLUDES your local HEAD \u{2014} your own work is in it.".to_string()
        }
        Some(Value::Bool(false)) => {
            " That run PREDATES your local HEAD \u{2014} it is not your change.".to_string()
        }
        _ => match status.get("local_head_reason") {
            Some(Value::String(r)) if !r.is_empty() && r != "not applicable" => {
                format!(" Whether it includes your HEAD is unknown ({r}).")
            }
            _ => String::new(),
        },
    };
    let title_part = if title.is_empty() {
        String::new()
    } else {
        format!(" ({})", title.chars().take(70).collect::<String>())
    };
    let url_part = if url.is_empty() {
        String::new()
    } else {
        format!(" See {url}")
    };
    Ok(Some(format!(
        "main is RED: the latest {WORKFLOW} run failed at {sha}{title_part}.{}{whose}{url_part} \
         pr-smoke green is merge authorization, not proof main is green.",
        age_phrase(age)
    )))
}

/// `main_ci_blocks_close`: the red-main state blocking this close, or `None`.
///
/// `repo_root` is the repository the WORK lands in. UNKNOWN DOES NOT BLOCK: an absent `gh`, a
/// rate limit, a run nobody has started and an unreadable answer all read unknown, and only a
/// KNOWN failure returns the state. `force` bypasses it (the caller records the bypass).
pub fn main_ci_blocks_close(
    runner: &dyn Subprocess,
    repo_root: &Path,
    force: bool,
    now: &str,
) -> Option<Map<String, Value>> {
    if force {
        return None;
    }
    let state = main_ci_status(runner, Some(repo_root), 5, now).ok()?;
    (state.get("status") == Some(&Value::String("failure".into()))).then_some(state)
}

/// `project_repo_root`: the checkout a project's work actually lands in, or `None`.
///
/// A path that is not a checkout cannot have a default branch to be red, and asking about one
/// is how a test in a temporary directory ends up consulting GitHub.
pub fn project_repo_root(db: Option<&Path>, project_id: Option<&str>) -> Option<PathBuf> {
    let project_id = project_id.filter(|p| !p.is_empty())?;
    let db = db?;
    let conn = Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY).ok()?;
    let path: Sql = conn
        .query_row(
            "SELECT project_path FROM business_projects WHERE project_id = ?",
            [project_id],
            |r| r.get(0),
        )
        .ok()?;
    let text = match path {
        Sql::Text(t) => t,
        Sql::Integer(i) if i != 0 => i.to_string(),
        _ => return None,
    };
    if text.is_empty() {
        return None;
    }
    let candidate = PathBuf::from(text);
    candidate.join(".git").exists().then_some(candidate)
}
