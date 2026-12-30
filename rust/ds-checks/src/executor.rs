//! `core/work_orders/verify_executor.py`: execute the SQL-CHECK and TEST-CHECK lines of a work
//! order's acceptance criteria and report each as the dict Python reports.
//!
//! A check is a `serde_json` object with Python's keys in Python's order (`kind`, `expr`,
//! `passed`, `result`, `error`, then for a TEST-CHECK `executed`, `runner` and whatever the
//! run adds, and last `ran_in`), so a whole result can be compared with Python's
//! `json.dumps` of the same dict.
//!
//! # Differences from Python
//!
//! * `validation.result_recorded` telemetry is not emitted (Python writes one spool event per
//!   check, best effort); this crate writes nothing. The gates in `gates.rs` have `_observed`
//!   forms that hand each check to a caller, which is how a door writes those events.
//! * A bare TEST-CHECK target runs `<python> -m pytest <target> -q --tb=short --no-header`
//!   with `python` from [`Options`] where Python uses `sys.executable`. A project that declares
//!   `.dream-studio/standards.yml` is refused for a bare target ("could not run", never run with
//!   pytest): reading its YAML is not ported, and guessing is the bug that file exists to stop.
//!   `cmd:` targets are unaffected.
//! * The text of an operating-system error (command or directory not found, anything else the
//!   spawn can raise) is built to read as Python's does on the same platform, and is checked as
//!   text only; a failure Python words from its own runtime reads as Rust's `io::Error`.
//! * A SQLite floating-point result that Python's `json.dumps` prints in exponent form
//!   (`1e+100`) prints as `serde_json` does (`1e100`).
//! * `str(project_root)` is `Path.display()`; Python's `Path` also normalises separators.
//! * Standard input is closed for the child (Python inherits it).
//!
//! What a SQL-CHECK may not do is NOT a difference: ATTACH, DETACH (and so `VACUUM INTO`, which
//! SQLite reports as an ATTACH), a PRAGMA statement, and every statement that is not a read-only
//! SELECT (a TEMP table, BEGIN, SAVEPOINT, an INSERT...) are refused with Python's text, by a
//! SQLite authorizer on both sides (`REFUSE_ATTACH`, `REFUSE_PRAGMA` and `REFUSE_STATEMENT` here,
//! `_REFUSE_ATTACH`, `_REFUSE_PRAGMA` and `_REFUSE_STATEMENT` there). So is the one thing a read
//! may do that is not a read: a virtual table module (rtree) writes its shadow tables while a
//! SELECT runs, which both sides allow under the same rule (`shadow_table_names`).

use std::collections::HashSet;
use std::path::Path;
use std::process::Command;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use ds_authority::close_gates::{check_lines, Task};
use ds_authority::error::py_message;
use ds_authority::pytext;
use rusqlite::ffi;
use rusqlite::hooks::{AuthAction, AuthContext, Authorization};
use rusqlite::types::{Value as Sql, ValueRef};
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Map, Value};

use crate::shlex;

/// One check's result, as Python's dict.
pub type Check = Map<String, Value>;

/// `_TEST_CHECK_TIMEOUT`.
pub const TEST_CHECK_TIMEOUT: Duration = Duration::from_secs(300);

/// What a TEST-CHECK run needs that Python takes from its own process.
#[derive(Debug, Clone)]
pub struct Options {
    /// The interpreter a bare pytest node id runs under (`sys.executable` in Python).
    pub python: String,
    /// `_TEST_CHECK_TIMEOUT`.
    pub timeout: Duration,
}

impl Default for Options {
    fn default() -> Self {
        Options {
            python: std::env::var("DS_PYTHON").unwrap_or_else(|_| "python3".into()),
            timeout: TEST_CHECK_TIMEOUT,
        }
    }
}

/// `{task title -> checks}` in first-insertion order, a repeated title replacing the earlier
/// checks in the earlier slot, as assigning a dict key does.
pub type Results = Vec<(Sql, Vec<Check>)>;

/// `_PYTEST_EXIT_MEANING`.
fn pytest_exit_meaning(code: i64) -> Option<&'static str> {
    Some(match code {
        1 => "tests ran and FAILED",
        2 => "pytest was interrupted (Ctrl-C or internal error)",
        3 => "internal pytest error",
        4 => "pytest USAGE ERROR \u{2014} the node id is wrong or the file does not exist here",
        5 => "NO TESTS COLLECTED \u{2014} nothing matched this node id in this checkout",
        _ => return None,
    })
}

/// An exit code as Python's `subprocess` reports it. On Windows that is the process's 32-bit
/// status as an unsigned number, while `ExitStatus::code` hands Rust the same bits as an `i32`,
/// so a crashed child (`0xC0000005`) was recorded as -1073741819 instead of 3221225477.
fn reported_exit_code(code: i32) -> i64 {
    if cfg!(windows) {
        i64::from(code as u32)
    } else {
        i64::from(code)
    }
}

fn is_unaddressed(code: i64) -> bool {
    code == 4 || code == 5
}

/// `_test_check_failure_reason`.
pub fn test_check_failure_reason(code: i64, is_pytest: bool) -> String {
    if !is_pytest {
        return format!("TEST-CHECK command exited with code {code}");
    }
    let Some(meaning) = pytest_exit_meaning(code) else {
        return format!("TEST-CHECK exited with code {code}");
    };
    if is_unaddressed(code) {
        return format!(
            "TEST-CHECK could not run: {meaning} (exit {code}). This is NOT a test failure \u{2014} \
             the check is misaddressed, or this checkout does not contain the delivered work. \
             Verify from the branch/commit where the work landed, or repoint the acceptance \
             criterion."
        );
    }
    format!("TEST-CHECK failed: {meaning} (exit {code})")
}

/// What `cmd_argv` found in a TEST-CHECK expression.
#[derive(Debug, PartialEq, Eq)]
pub enum CmdForm {
    /// An ordinary pytest node id.
    NotCmd,
    /// `cmd: <command>`, split into an argv.
    Argv(Vec<String>),
    /// `cmd:` naming nothing runnable: `"unparseable"` (with Python's `ValueError` text) or
    /// `"empty"`.
    Problem(&'static str, String),
}

/// `cmd_argv(expr)`.
pub fn cmd_argv(expr: &str) -> CmdForm {
    let stripped = pytext::strip(expr);
    let head: String = stripped.chars().take(4).collect();
    if !head.eq_ignore_ascii_case("cmd:") {
        return CmdForm::NotCmd;
    }
    let raw = pytext::strip(&stripped[4..]);
    match shlex::split(raw) {
        Err(detail) => CmdForm::Problem("unparseable", detail),
        Ok(argv) if argv.is_empty() => CmdForm::Problem("empty", String::new()),
        Ok(argv) => CmdForm::Argv(argv),
    }
}

/// `_runner_identity()`.
pub fn runner_identity() -> Value {
    let var = |name: &str| {
        std::env::var(name)
            .ok()
            .filter(|v| !v.is_empty())
            .unwrap_or_else(|| "unknown".into())
    };
    json!({
        // The id the harness gave the launched run (`core/verified_runs/run_id.py`).
        "run": var("DS_RUN_ID"),
        "session": var("CLAUDE_SESSION_ID"),
        "adapter": var("DS_ADAPTER_ID"),
        "host": hostname(),
        "pid": std::process::id().to_string(),
    })
}

/// `socket.gethostname()`, from what the platform exposes without a new dependency.
fn hostname() -> String {
    let from_env = std::env::var("COMPUTERNAME").ok();
    let from_proc = std::fs::read_to_string("/proc/sys/kernel/hostname").ok();
    let from_cmd = || {
        Command::new("hostname")
            .output()
            .ok()
            .filter(|o| o.status.success())
            .map(|o| String::from_utf8_lossy(&o.stdout).into_owned())
    };
    from_env
        .or(from_proc)
        .or_else(from_cmd)
        .map(|h| h.trim().to_string())
        .filter(|h| !h.is_empty())
        .unwrap_or_else(|| "unknown".into())
}

/// `repr` of a `bytes` value, for a SQLite blob result.
fn repr_bytes(b: &[u8]) -> String {
    let quote = if b.contains(&b'\'') && !b.contains(&b'"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::from("b");
    out.push(quote);
    for &byte in b {
        match byte {
            b'\\' => out.push_str("\\\\"),
            b'\t' => out.push_str("\\t"),
            b'\n' => out.push_str("\\n"),
            b'\r' => out.push_str("\\r"),
            c if c as char == quote => {
                out.push('\\');
                out.push(c as char);
            }
            0x20..=0x7e => out.push(byte as char),
            _ => out.push_str(&format!("\\x{byte:02x}")),
        }
    }
    out.push(quote);
    out
}

/// What the first `sqlite3_prepare_v2` of a SQL text makes of it.
#[derive(Debug, PartialEq, Eq)]
enum Shape {
    /// Nothing to run (empty, or only whitespace and comments).
    Empty,
    /// One statement, or a first statement that does not prepare (rusqlite reports why).
    One,
    /// Something follows the first statement besides whitespace and comments.
    Many,
}

/// CPython's `lstrip_sql`: is anything left once whitespace and comments are skipped?
fn has_more_sql(tail: &[u8]) -> bool {
    let mut i = 0;
    while i < tail.len() {
        match tail[i] {
            b' ' | b'\t' | b'\n' | 0x0c | b'\r' => i += 1,
            b'-' if tail.get(i + 1) == Some(&b'-') => {
                while i < tail.len() && tail[i] != b'\n' {
                    i += 1;
                }
            }
            b'/' if tail.get(i + 1) == Some(&b'*') => {
                match tail[i + 2..].windows(2).position(|w| w == b"*/") {
                    Some(end) => i += 2 + end + 2,
                    None => return false,
                }
            }
            _ => return true,
        }
    }
    false
}

/// Prepare `sql` once through SQLite itself, as CPython's `sqlite3` module does, to learn what
/// rusqlite hides: whether the text is empty and whether it holds more than one statement.
fn shape(conn: &Connection, sql: &str) -> Result<Shape, String> {
    let c_sql = std::ffi::CString::new(sql)
        .map_err(|_| "the query contains a null character".to_string())?;
    let mut stmt: *mut rusqlite::ffi::sqlite3_stmt = std::ptr::null_mut();
    let mut tail: *const std::os::raw::c_char = std::ptr::null();
    // SAFETY: `conn.handle()` is a live connection for the duration of the call; `c_sql` is a
    // NUL-terminated string that outlives it; the statement is finalised before returning and
    // `tail` points into `c_sql`, which is read before it is dropped.
    unsafe {
        let rc = rusqlite::ffi::sqlite3_prepare_v2(
            conn.handle(),
            c_sql.as_ptr(),
            -1,
            &mut stmt,
            &mut tail,
        );
        if rc != rusqlite::ffi::SQLITE_OK {
            return Ok(Shape::One);
        }
        let empty = stmt.is_null();
        rusqlite::ffi::sqlite3_finalize(stmt);
        if !tail.is_null() && has_more_sql(std::ffi::CStr::from_ptr(tail).to_bytes()) {
            return Ok(Shape::Many);
        }
        Ok(if empty { Shape::Empty } else { Shape::One })
    }
}

fn base_check(kind: &str, expr: &str) -> Check {
    let mut check = Map::new();
    check.insert("kind".into(), json!(kind));
    check.insert("expr".into(), json!(expr));
    check.insert("passed".into(), json!(false));
    check.insert("result".into(), Value::Null);
    check.insert("error".into(), Value::Null);
    check
}

/// `_REFUSE_ATTACH`: the check's error for an ATTACH, a DETACH or a `VACUUM INTO`.
const REFUSE_ATTACH: &str = "SQL-CHECK refused: ATTACH and DETACH are not allowed -- a check \
     reads only the authority database (VACUUM INTO attaches its target, so it is refused with \
     them)";

/// `_REFUSE_PRAGMA`: the check's error for a PRAGMA statement.
const REFUSE_PRAGMA: &str = "SQL-CHECK refused: PRAGMA statements are not allowed -- a check \
     may not read or change connection state (the table-valued pragma_*() functions, such as \
     pragma_table_info, are allowed)";

/// `_REFUSE_STATEMENT`: the check's error for anything that is not a read-only SELECT. A
/// check that left a temp table or an open transaction behind would change what the next check
/// on the same connection sees.
const REFUSE_STATEMENT: &str = "SQL-CHECK refused: a check is one read-only SELECT statement -- \
     CREATE, INSERT, UPDATE, DELETE, DROP, ALTER, ANALYZE, REINDEX, BEGIN, COMMIT, ROLLBACK, \
     SAVEPOINT and RELEASE are not allowed, so a check leaves nothing behind for the next check \
     on the same connection";

/// What the authorizer has seen of the statement being prepared.
#[derive(Default)]
struct Authorized {
    /// Whether the first action of the statement was a PRAGMA. A PRAGMA statement's first
    /// authorizer call is the pragma itself; a `SELECT ... FROM pragma_x()` starts with its
    /// SELECT and reaches the pragma later, inside the virtual table. SQLite exposes only
    /// read-only pragmas as functions, so that form is allowed.
    first_is_pragma: Option<bool>,
    /// Whether the first action of the statement was a SELECT. A statement that is itself a
    /// write starts with its write; only a SELECT can have a virtual table module write for it.
    first_is_select: Option<bool>,
    /// The first refusal, as the check's error.
    refused: Option<&'static str>,
}

/// SELECT, READ, FUNCTION and RECURSIVE are the whole of a read-only query. An action the binding
/// does not name (`Unknown`) is judged by its code, because rusqlite only names a READ or a
/// FUNCTION that arrives with its table, column or function name.
fn is_read_only(action: &AuthAction<'_>) -> bool {
    match action {
        AuthAction::Select
        | AuthAction::Read { .. }
        | AuthAction::Function { .. }
        | AuthAction::Recursive => true,
        AuthAction::Unknown { code, .. } => [
            ffi::SQLITE_SELECT,
            ffi::SQLITE_READ,
            ffi::SQLITE_FUNCTION,
            ffi::SQLITE_RECURSIVE,
        ]
        .contains(code),
        _ => false,
    }
}

/// `_SHADOW_SUFFIXES`: the tables each virtual table module creates beside the table itself,
/// `<name>_<suffix>`. A module that is not here has no shadow table a read may write.
fn shadow_suffixes(module: &str) -> &'static [&'static str] {
    match module {
        "rtree" | "rtree_i32" => &["node", "rowid", "parent"],
        "fts5" => &["data", "idx", "content", "docsize", "config"],
        // fts4 adds docsize and stat to what fts3 creates; SQLite creates neither for fts3
        "fts4" => &["content", "segments", "segdir", "docsize", "stat"],
        "fts3" => &["content", "segments", "segdir"],
        _ => &[],
    }
}

const CREATE_VIRTUAL: &str = "CREATE VIRTUAL TABLE";

/// SQLite's tokenizer's whitespace: these five characters, not what `char::is_whitespace` or
/// Python's `str.isspace` know (U+001C, U+0085, ...). SQLite compares names without regard to
/// ASCII case only, so every case fold here is ASCII.
fn is_sql_space(c: char) -> bool {
    matches!(c, ' ' | '\t' | '\n' | '\x0c' | '\r')
}

/// `_skip_trivia`: skip whitespace and comments (`/* */`, `-- ` to the end of the line).
fn skip_trivia(chars: &[char], mut i: usize) -> usize {
    let n = chars.len();
    let at = |i: usize, a: char, b: char| chars.get(i) == Some(&a) && chars.get(i + 1) == Some(&b);
    while i < n {
        if is_sql_space(chars[i]) {
            i += 1;
        } else if at(i, '/', '*') {
            i = (i + 2..n)
                .find(|&k| at(k, '*', '/'))
                .map_or(n, |end| end + 2);
        } else if at(i, '-', '-') {
            i = (i..n).find(|&k| chars[k] == '\n').unwrap_or(n);
        } else {
            break;
        }
    }
    i
}

/// `_is_ident_char`: a character of an unquoted identifier: ASCII letters, digits, `_` and `$`,
/// or any character above ASCII (which is how SQLite tokenizes one).
fn is_ident_char(c: char) -> bool {
    c.is_ascii_alphanumeric() || c == '_' || c == '$' || !c.is_ascii()
}

/// `_read_name`: one identifier at `i`, quoted (`"x"`, `'x'`, backtick, `[x]`) or bare. The name
/// as written with its quotes removed, and the index after it; `None` when there is none.
fn read_name(chars: &[char], i: usize) -> Option<(String, usize)> {
    let n = chars.len();
    if i < n && "\"`'[".contains(chars[i]) {
        let close = if chars[i] == '[' { ']' } else { chars[i] };
        let mut j = i + 1;
        let mut text = String::new();
        while j < n {
            if chars[j] == close {
                if close != ']' && chars.get(j + 1) == Some(&close) {
                    text.push(close);
                    j += 2;
                    continue;
                }
                return Some((text, j + 1));
            }
            text.push(chars[j]);
            j += 1;
        }
        return None;
    }
    let mut j = i;
    while j < n && is_ident_char(chars[j]) {
        j += 1;
    }
    (j > i).then(|| (chars[i..j].iter().collect(), j))
}

/// `_using_module`: the module a `CREATE VIRTUAL TABLE <name> USING <module>(...)` names,
/// lower-cased; `None` for anything the parse does not recognise, which allows nothing. SQLite
/// stores the statement as typed, from the table name on, with the schema prefix removed, so
/// comments and quoting survive: `x/*a USING rtree*/ USING fts5vocab(...)` is an fts5vocab
/// table, and `USING "rtree"` is an rtree one.
fn using_module(sql: &str) -> Option<String> {
    let chars: Vec<char> = sql.chars().collect();
    let head: String = chars.iter().take(CREATE_VIRTUAL.len()).collect();
    if !head.eq_ignore_ascii_case(CREATE_VIRTUAL) {
        return None;
    }
    let i = skip_trivia(&chars, CREATE_VIRTUAL.len());
    let (_, after_name) = read_name(&chars, i)?;
    let i = skip_trivia(&chars, after_name);
    let using: String = chars[i..chars.len().min(i + 5)].iter().collect();
    if !using.eq_ignore_ascii_case("USING") {
        return None;
    }
    let i = i + 5;
    if chars.get(i).is_some_and(|&c| is_ident_char(c)) {
        return None; // USINGfts5
    }
    let (module, _) = read_name(&chars, skip_trivia(&chars, i))?;
    (!module.is_empty()).then(|| module.to_ascii_lowercase())
}

/// `_shadow_table_names`: the lower-cased names of the shadow tables of the virtual tables the
/// main schema declares: `<virtual table>_<suffix>` for each suffix the table's module creates,
/// leaving out any name that is itself a declared virtual table or a view (`rt_aux`, a second
/// rtree table, is not a shadow table of `rt`). Read before the authorizer is installed, because
/// the authorizer judges every statement the connection prepares, this one included. A schema
/// that cannot be read has none; the check's own statement then reports the real error.
fn shadow_table_names(conn: &Connection) -> HashSet<String> {
    let read = || -> rusqlite::Result<Vec<(String, String, Option<String>)>> {
        let mut stmt = conn
            .prepare("SELECT type, name, sql FROM sqlite_master WHERE type IN ('table', 'view')")?;
        let rows = stmt.query_map([], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))?;
        rows.collect()
    };
    shadow_tables_of(read().unwrap_or_default())
}

/// `_shadow_tables_of`: `shadow_table_names` over the `(type, name, sql)` rows of the schema.
fn shadow_tables_of(rows: Vec<(String, String, Option<String>)>) -> HashSet<String> {
    let mut declared: Vec<(String, &'static [&'static str])> = Vec::new();
    let mut taken: HashSet<String> = HashSet::new();
    for (kind, name, sql) in rows {
        let name = name.to_ascii_lowercase();
        if kind == "view" {
            taken.insert(name);
        } else if let Some(sql) = sql.filter(|sql| {
            sql.chars()
                .take(CREATE_VIRTUAL.len())
                .collect::<String>()
                .eq_ignore_ascii_case(CREATE_VIRTUAL)
        }) {
            let suffixes = using_module(&sql).map_or(&[][..], |module| shadow_suffixes(&module));
            taken.insert(name.clone());
            declared.push((name, suffixes));
        }
    }
    declared
        .iter()
        .flat_map(|(name, suffixes)| {
            suffixes
                .iter()
                .map(move |suffix| format!("{name}_{suffix}"))
        })
        .filter(|shadow| !taken.contains(shadow))
        .collect()
}

/// The table an INSERT, UPDATE or DELETE action writes. An action the binding does not name is
/// judged by its code, as in `is_read_only`.
fn written_table<'a>(action: &AuthAction<'a>) -> Option<&'a str> {
    match *action {
        AuthAction::Insert { table_name }
        | AuthAction::Update { table_name, .. }
        | AuthAction::Delete { table_name } => Some(table_name),
        AuthAction::Unknown {
            code,
            arg1: Some(table),
            ..
        } if [ffi::SQLITE_INSERT, ffi::SQLITE_UPDATE, ffi::SQLITE_DELETE].contains(&code) => {
            Some(table)
        }
        _ => None,
    }
}

/// Is the table written a shadow table of a declared virtual table, in the main database? Only a
/// virtual table module writes while a SELECT runs.
fn is_virtual_table_write(
    shadow_tables: &HashSet<String>,
    table: &str,
    database: Option<&str>,
) -> bool {
    database == Some("main") && shadow_tables.contains(&table.to_ascii_lowercase())
}

/// The authorizer of Python's `run_check_query`: refuse ATTACH, DETACH, a PRAGMA statement and
/// every action that is not part of a read-only query, remembering why, because SQLite itself
/// only says "not authorized". The allow-list covers EVERY action of the statement, not only its
/// first: a statement is read-only only if all of it is. The one exception is a write to a
/// declared virtual table's shadow table by a statement whose FIRST action is a SELECT.
fn install_authorizer(conn: &Connection, shadow_tables: HashSet<String>) -> Arc<Mutex<Authorized>> {
    let state = Arc::new(Mutex::new(Authorized::default()));
    let seen = Arc::clone(&state);
    conn.authorizer(Some(move |ctx: AuthContext<'_>| {
        let mut st = seen.lock().unwrap();
        let is_pragma = matches!(ctx.action, AuthAction::Pragma { .. });
        let is_select = matches!(ctx.action, AuthAction::Select)
            || matches!(ctx.action, AuthAction::Unknown { code, .. } if code == ffi::SQLITE_SELECT);
        let first = *st.first_is_pragma.get_or_insert(is_pragma);
        let first_select = *st.first_is_select.get_or_insert(is_select);
        let module_write = first_select
            && written_table(&ctx.action)
                .is_some_and(|t| is_virtual_table_write(&shadow_tables, t, ctx.database_name));
        let reason = match ctx.action {
            _ if module_write => None,
            AuthAction::Attach { .. } | AuthAction::Detach { .. } => Some(REFUSE_ATTACH),
            AuthAction::Pragma { .. } if first => Some(REFUSE_PRAGMA),
            AuthAction::Pragma { .. } => None,
            ref action if is_read_only(action) => None,
            _ => Some(REFUSE_STATEMENT),
        };
        match reason {
            Some(why) => {
                st.refused.get_or_insert(why);
                Authorization::Deny
            }
            None => Authorization::Allow,
        }
    }));
    state
}

/// `_run_one_sql_check(expr, db_path)`: the query runs on a connection opened `mode=ro`.
///
/// Python applies no other rule to the text: a failing parse, a second statement, a bound
/// parameter, a write (refused by the read-only connection) are all reported as the check's
/// error, and a statement that returns no row fails the check. The one rule it does apply is
/// what `run_check_query` applies: ATTACH, DETACH, PRAGMA statements and anything that is not a
/// read-only SELECT are refused.
pub fn run_sql_check(expr: &str, db_path: &Path) -> Check {
    let mut check = base_check("SQL-CHECK", expr);
    let uri = format!("file:{}?mode=ro", db_path.display());
    let outcome = (|| -> Result<Option<(Value, bool)>, String> {
        let conn = Connection::open_with_flags(
            &uri,
            OpenFlags::SQLITE_OPEN_READ_WRITE
                | OpenFlags::SQLITE_OPEN_CREATE
                | OpenFlags::SQLITE_OPEN_URI,
        )
        // rusqlite appends the path it was given to an open failure; Python's text has none.
        .map_err(|e| {
            let message = py_message(&e);
            message
                .strip_suffix(&format!(": {uri}"))
                .unwrap_or(&message)
                .to_string()
        })?;
        // Installed before `shape`, as Python's authorizer is before its `execute`: a first
        // statement that is refused is a refusal, not "one statement at a time".
        let authorized = install_authorizer(&conn, shadow_table_names(&conn));
        let refusal = |message: String| -> String {
            authorized
                .lock()
                .unwrap()
                .refused
                .map_or(message, str::to_string)
        };
        match shape(&conn, expr)? {
            Shape::Empty => return Ok(None),
            Shape::Many => return Err("You can only execute one statement at a time.".into()),
            Shape::One => {}
        }
        let mut stmt = conn.prepare(expr).map_err(|e| refusal(py_message(&e)))?;
        let wanted = stmt.parameter_count();
        if wanted > 0 {
            return Err(format!(
                "Incorrect number of bindings supplied. The current statement uses {wanted}, and \
                 there are 0 supplied."
            ));
        }
        let mut rows = stmt.query([]).map_err(|e| refusal(py_message(&e)))?;
        let Some(row) = rows.next().map_err(|e| refusal(py_message(&e)))? else {
            return Ok(None);
        };
        let value = row.get_ref(0).map_err(|e| py_message(&e))?;
        Ok(Some(match value {
            ValueRef::Null => (Value::Null, false),
            ValueRef::Integer(i) => (json!(i), i != 0),
            ValueRef::Real(f) => (json!(f), f != 0.0),
            ValueRef::Text(t) => {
                let s = String::from_utf8_lossy(t).into_owned();
                let truthy = !s.is_empty();
                (Value::String(s), truthy)
            }
            ValueRef::Blob(b) => (Value::String(repr_bytes(b)), !b.is_empty()),
        }))
    })();
    match outcome {
        Ok(None) => {
            check.insert(
                "error".into(),
                json!("SQL-CHECK returned no rows \u{2014} condition false"),
            );
        }
        Ok(Some((value, passed))) => {
            check.insert("result".into(), value);
            check.insert("passed".into(), json!(passed));
        }
        Err(message) => {
            check.insert("error".into(), json!(message));
        }
    }
    check
}

/// How the platform words "the file/directory is not there" for a spawn, as Python's
/// `OSError` text does. `windows` selects the spelling so both can be tested anywhere.
pub fn spawn_error_text(windows: bool, argv0: &str, cwd: Option<&str>) -> SpawnError {
    match (windows, cwd) {
        // A missing working directory: `NotADirectoryError` on Windows (so the generic branch),
        // `FileNotFoundError` naming the directory elsewhere.
        (true, Some(_)) => SpawnError::Other(
            "[WinError 267] The directory name is invalid".into(),
            "NotADirectoryError",
        ),
        (false, Some(dir)) => SpawnError::NotFound(format!(
            "[Errno 2] No such file or directory: {}",
            pytext::repr_str(dir)
        )),
        (true, None) => {
            SpawnError::NotFound("[WinError 2] The system cannot find the file specified".into())
        }
        (false, None) => SpawnError::NotFound(format!(
            "[Errno 2] No such file or directory: {}",
            pytext::repr_str(argv0)
        )),
    }
}

/// A spawn failure, classified as Python's `except` clauses classify it.
#[derive(Debug, PartialEq, Eq)]
pub enum SpawnError {
    /// `FileNotFoundError` with its `str`.
    NotFound(String),
    /// Any other exception: its `str` and its class name.
    Other(String, &'static str),
}

/// `stdout` as Python's `text=True, encoding="utf-8", errors="replace"` yields it.
fn decode(bytes: &[u8]) -> String {
    String::from_utf8_lossy(bytes)
        .replace("\r\n", "\n")
        .replace('\r', "\n")
}

/// The argv of a TEST-CHECK, or the result to return instead.
fn test_check_argv(
    stripped: &str,
    project_root: Option<&Path>,
    opts: &Options,
    check: &mut Check,
) -> Result<(Vec<String>, bool), ()> {
    match cmd_argv(stripped) {
        CmdForm::Problem("unparseable", detail) => {
            let raw = pytext::strip(&stripped[4..]);
            check.insert(
                "error".into(),
                json!(format!(
                    "TEST-CHECK cmd: unparseable command {} \u{2014} {detail}",
                    pytext::repr_str(raw)
                )),
            );
            check.insert(
                "not_executed_reason".into(),
                json!("the command could not be parsed into argv"),
            );
            Err(())
        }
        CmdForm::Problem(_, _) => {
            check.insert("error".into(), json!("TEST-CHECK cmd: empty command"));
            check.insert("not_executed_reason".into(), json!("the command was empty"));
            Err(())
        }
        CmdForm::Argv(argv) => Ok((argv, true)),
        CmdForm::NotCmd => {
            if let Some(root) = project_root {
                if root.join(".dream-studio").join("standards.yml").is_file() {
                    let reason = "this project declares .dream-studio/standards.yml, which names \
                                  how its tests run and which the Rust executor does not read; a \
                                  bare target would be run with pytest, which is what that file \
                                  exists to prevent. Write the check as `TEST-CHECK: cmd: \
                                  <command>`.";
                    check.insert(
                        "error".into(),
                        json!(format!("TEST-CHECK could not run: {reason}")),
                    );
                    check.insert("not_executed_reason".into(), json!(reason));
                    return Err(());
                }
            }
            Ok((
                vec![
                    opts.python.clone(),
                    "-m".into(),
                    "pytest".into(),
                    stripped.to_string(),
                    "-q".into(),
                    "--tb=short".into(),
                    "--no-header".into(),
                ],
                false,
            ))
        }
    }
}

/// `_run_one_test_check(expr, project_root)`.
pub fn run_test_check(expr: &str, project_root: Option<&Path>, opts: &Options) -> Check {
    let mut check = base_check("TEST-CHECK", expr);
    check.insert("executed".into(), json!(false));
    check.insert("runner".into(), runner_identity());

    let cwd = project_root.map(|p| p.display().to_string());
    let stripped = pytext::strip(expr);
    let Ok((argv, is_cmd)) = test_check_argv(stripped, project_root, opts, &mut check) else {
        return check;
    };

    let mut command = Command::new(&argv[0]);
    command.args(&argv[1..]);
    if let Some(dir) = &cwd {
        command.current_dir(dir);
    }
    let limits = ds_native::contain::Limits {
        timeout: opts.timeout,
        memory_bytes: None,
        max_output_bytes: 8 << 20,
    };
    match ds_native::contain::run(command, &limits) {
        Ok(outcome) if outcome.timed_out => {
            check.insert(
                "error".into(),
                json!(format!(
                    "TEST-CHECK timed out after {}s",
                    opts.timeout.as_secs()
                )),
            );
            check.insert("executed".into(), json!(false));
            check.insert(
                "not_executed_reason".into(),
                json!("timed out before producing a verdict"),
            );
        }
        Ok(outcome) => {
            let text = decode(&outcome.stdout) + &decode(&outcome.stderr);
            let code = outcome
                .exit_code
                .map(reported_exit_code)
                .or(outcome.signal.map(|s| -i64::from(s)))
                .unwrap_or(-1);
            check.insert(
                "result".into(),
                json!(text.chars().take(2000).collect::<String>()),
            );
            check.insert("passed".into(), json!(code == 0));
            check.insert("exit_code".into(), json!(code));
            check.insert("executed".into(), json!(true));
            if code != 0 {
                check.insert(
                    "error".into(),
                    json!(test_check_failure_reason(code, !is_cmd)),
                );
                check.insert("unaddressed".into(), json!(is_unaddressed(code) && !is_cmd));
            }
        }
        Err(err) => {
            let missing_dir = cwd.as_deref().is_some_and(|d| !Path::new(d).is_dir());
            let classified = if err.kind() == std::io::ErrorKind::NotFound || missing_dir {
                spawn_error_text(
                    cfg!(windows),
                    &argv[0],
                    if missing_dir { cwd.as_deref() } else { None },
                )
            } else {
                SpawnError::Other(err.to_string(), "OSError")
            };
            check.insert("executed".into(), json!(false));
            match classified {
                SpawnError::NotFound(text) => {
                    check.insert(
                        "error".into(),
                        json!(format!(
                            "TEST-CHECK command not found (cwd={}) \u{2014} {text}",
                            cwd.as_deref().unwrap_or(".")
                        )),
                    );
                    check.insert(
                        "not_executed_reason".into(),
                        json!("the command does not exist here"),
                    );
                }
                SpawnError::Other(text, class) => {
                    check.insert("error".into(), json!(text));
                    check.insert(
                        "not_executed_reason".into(),
                        json!(format!("{class} before the check produced a verdict")),
                    );
                }
            }
        }
    }
    check
}

/// `_execution_context(kind, project_root, db_path)`.
fn execution_context(kind: &str, project_root: Option<&Path>, db_path: &Path) -> String {
    match kind {
        "TEST-CHECK" => match project_root {
            None => "the current process directory (the Dream Studio repo) -- no project root \
                     was resolved, so this did NOT run in the work order's own repo"
                .to_string(),
            Some(root) => root.display().to_string(),
        },
        "SQL-CHECK" => format!(
            "the authority database at {} (not a repository root)",
            db_path.display()
        ),
        _ => "unknown -- the check kind was not recognised, so nothing was executed".to_string(),
    }
}

/// `run_executable_checks(tasks, db_path, project_root)`.
pub fn run_executable_checks(
    tasks: &[Task],
    db_path: &Path,
    project_root: Option<&Path>,
    opts: &Options,
) -> Results {
    let mut results: Results = Vec::new();
    for task in tasks {
        let mut checks = Vec::new();
        for (token, expr) in check_lines(&task.acceptance_criteria) {
            let mut check = match token.as_str() {
                "SQL-CHECK" => run_sql_check(&expr, db_path),
                "TEST-CHECK" => run_test_check(&expr, project_root, opts),
                _ => {
                    let mut c = base_check(&token, &expr);
                    c.insert(
                        "error".into(),
                        json!(format!(
                            "Unknown check kind: {} \u{2014} fail-closed",
                            pytext::repr_str(&token)
                        )),
                    );
                    c
                }
            };
            let kind = check
                .get("kind")
                .and_then(Value::as_str)
                .unwrap_or(&token)
                .to_string();
            check.insert(
                "ran_in".into(),
                json!(execution_context(&kind, project_root, db_path)),
            );
            checks.push(check);
        }
        if checks.is_empty() {
            continue;
        }
        match results.iter_mut().find(|(t, _)| *t == task.title) {
            Some(slot) => slot.1 = checks,
            None => results.push((task.title.clone(), checks)),
        }
    }
    results
}

/// The results as the JSON object Python builds: `{title: [check, ...]}`.
pub fn results_json(results: &Results) -> Value {
    let mut map = Map::new();
    for (title, checks) in results {
        let key = match title {
            Sql::Text(t) => t.clone(),
            Sql::Null => "null".to_string(),
            Sql::Integer(i) => i.to_string(),
            Sql::Real(f) => pytext::repr_float(*f),
            Sql::Blob(_) => "<blob>".to_string(),
        };
        map.insert(
            key,
            Value::Array(checks.iter().cloned().map(Value::Object).collect()),
        );
    }
    Value::Object(map)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// `rt` is an rtree table, whose module INSERTs and DELETEs its shadow tables (`rt_node`,
    /// `rt_rowid`, `rt_parent`) while a plain SELECT runs.
    fn rtree_db(dir: &Path) -> std::path::PathBuf {
        let db = dir.join("rtree.db");
        Connection::open(&db)
            .unwrap()
            .execute_batch(
                "CREATE VIRTUAL TABLE rt USING rtree(id, x0, x1); \
                 INSERT INTO rt VALUES (1, 0, 1), (2, 5, 6);",
            )
            .unwrap();
        db
    }

    /// Run `sql` on a fresh read-only connection under the authorizer, given the shadow tables
    /// the authorizer is told about. A fresh connection each time: an rtree table keeps the
    /// statements it prepared on the connection, so only the first read reaches the authorizer.
    fn run(
        db: &Path,
        sql: &str,
        shadow_tables: Option<HashSet<String>>,
    ) -> (Option<i64>, Option<&'static str>) {
        let conn = Connection::open_with_flags(
            format!("file:{}?mode=ro", db.display()),
            OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_URI,
        )
        .unwrap();
        let shadow_tables = shadow_tables.unwrap_or_else(|| shadow_table_names(&conn));
        let state = install_authorizer(&conn, shadow_tables);
        let got = conn
            .prepare(sql)
            .and_then(|mut stmt| stmt.query_row([], |row| row.get::<_, i64>(0)))
            .ok();
        let refused = state.lock().unwrap().refused;
        (got, refused)
    }

    fn set(names: &[&str]) -> HashSet<String> {
        names.iter().map(|n| n.to_string()).collect()
    }

    #[test]
    fn the_schema_names_the_shadow_tables_of_its_virtual_tables() {
        let dir = tempfile::tempdir().unwrap();
        let db = rtree_db(dir.path());
        let conn = Connection::open(&db).unwrap();
        assert_eq!(
            shadow_table_names(&conn),
            set(&["rt_node", "rt_rowid", "rt_parent"])
        );
    }

    /// Each module creates only the suffixes SQLite really creates for it, a second virtual table
    /// that shares a prefix is not a shadow table of the first, and a view is none either.
    #[test]
    fn a_shadow_table_is_a_suffix_its_module_creates_of_a_name_nothing_else_declares() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("many.db");
        let conn = Connection::open(&db).unwrap();
        conn.execute_batch(
            "CREATE VIRTUAL TABLE rt USING rtree(id, x0, x1); \
             CREATE VIRTUAL TABLE rt_aux USING rtree(id, a, b); \
             CREATE VIRTUAL TABLE Ft USING fts5(c); \
             CREATE VIRTUAL TABLE ft_x USING fts5(c); \
             CREATE VIRTUAL TABLE f4 USING fts4(c); \
             CREATE VIRTUAL TABLE f4_x USING fts4(c); \
             CREATE VIRTUAL TABLE f3 USING fts3(c); \
             CREATE VIRTUAL TABLE \"a b\" USING fts5(c); \
             CREATE VIEW rt_view AS SELECT 1; \
             CREATE TABLE rt_foo (x);",
        )
        .unwrap();
        let shadows = shadow_table_names(&conn);
        for module in [
            ("rt", &["node", "rowid", "parent"][..]),
            ("rt_aux", &["node", "rowid", "parent"]),
            ("ft", &["data", "idx", "content", "docsize", "config"]),
            ("ft_x", &["data", "idx", "content", "docsize", "config"]),
            ("a b", &["data", "idx", "content", "docsize", "config"]),
            ("f4", &["content", "segments", "segdir", "docsize", "stat"]),
            (
                "f4_x",
                &["content", "segments", "segdir", "docsize", "stat"],
            ),
            ("f3", &["content", "segments", "segdir"]),
        ] {
            for suffix in module.1 {
                let name = format!("{}_{suffix}", module.0);
                assert!(shadows.contains(&name), "{name}");
            }
        }
        for not_shadow in [
            "rt",
            "rt_aux",
            "ft",
            "ft_x",
            "f4_x",
            "rt_view",
            "rt_foo",
            "rt_aux_x",
            "ft_x_y",
            "rt_data",
            "ft_node",
            "f3_idx",
            "f3_config",
            "f3_docsize",
            "f3_stat",
            "rt_NODE_x",
        ] {
            assert!(!shadows.contains(not_shadow), "{not_shadow}");
        }
        assert_eq!(shadows.len(), 3 + 3 + 5 + 5 + 5 + 5 + 5 + 3);
    }

    /// DEF-21: with the authorizer as the ONLY guard (a read-write connection), a write to a
    /// virtual table whose name merely starts with another's is refused, and nothing changes.
    /// Connecting an rtree table prepares statements of its own, so such a statement can start
    /// with a SELECT: the first action cannot be the whole test.
    #[test]
    fn the_authorizer_alone_keeps_a_write_to_a_prefix_sharing_virtual_table_out() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("prefix.db");
        Connection::open(&db)
            .unwrap()
            .execute_batch(
                "CREATE VIRTUAL TABLE rt USING rtree(id, x0, x1); \
                 CREATE VIRTUAL TABLE rt_aux USING rtree(id, a, b); \
                 CREATE VIRTUAL TABLE ft USING fts5(c); \
                 CREATE VIRTUAL TABLE ft_x USING fts5(c); \
                 CREATE VIRTUAL TABLE f4 USING fts4(c); \
                 CREATE VIRTUAL TABLE f4_x USING fts4(c); \
                 CREATE VIRTUAL TABLE f3 USING fts3(c); \
                 CREATE VIRTUAL TABLE f3_x USING fts3(c); \
                 INSERT INTO rt VALUES (1, 0, 1); INSERT INTO rt_aux VALUES (1, 0, 1); \
                 INSERT INTO ft VALUES ('a'); INSERT INTO ft_x VALUES ('a'); \
                 INSERT INTO f4 VALUES ('a'); INSERT INTO f4_x VALUES ('a'); \
                 INSERT INTO f3 VALUES ('a'); INSERT INTO f3_x VALUES ('a');",
            )
            .unwrap();
        let counts = |db: &Path| -> Vec<i64> {
            let conn = Connection::open(db).unwrap();
            [
                "rt_aux",
                "ft_x",
                "f4_x",
                "f3_x",
                "rt_aux_node",
                "ft_x_content",
                "f4_x_content",
            ]
            .iter()
            .map(|t| {
                conn.query_row(&format!("SELECT count(*) FROM {t}"), [], |r| r.get(0))
                    .unwrap()
            })
            .collect()
        };
        let before = counts(&db);
        for sql in [
            "DELETE FROM rt_aux",
            "UPDATE rt_aux SET b = 9",
            "DELETE FROM ft_x",
            "UPDATE ft_x SET c = 'z'",
            "DELETE FROM f4_x",
            "UPDATE f4_x SET c = 'z'",
            "DELETE FROM f3_x",
            "UPDATE f3_x SET c = 'z'",
            // and a REAL shadow table, written as the statement itself
            "DELETE FROM rt_aux_node WHERE nodeno = 1",
            "DELETE FROM ft_x_content",
            "UPDATE f4_x_content SET c0c = 'q'",
        ] {
            let conn = Connection::open(&db).unwrap();
            let state = install_authorizer(&conn, shadow_table_names(&conn));
            assert!(conn.execute(sql, []).is_err(), "{sql}");
            let why = state.lock().unwrap().refused;
            // The refusal class of a write to an FTS table depends on whether this SQLite
            // prepares fts's `PRAGMA data_version` before the DELETE; the verdict does not.
            assert!(
                why == Some(REFUSE_STATEMENT) || why == Some(REFUSE_PRAGMA),
                "{sql}: {why:?}"
            );
            if sql.contains("rt_aux") {
                assert_eq!(why, Some(REFUSE_STATEMENT), "{sql}");
            }
        }
        assert_eq!(counts(&db), before, "a refused write changed the database");
    }

    /// Over the schema rows themselves (SQLite will not create such a schema): a virtual table or
    /// a view that is called `rt_node` is not the rtree's shadow table, whatever the case.
    #[test]
    fn a_name_another_table_or_view_already_has_is_not_a_shadow_table() {
        let row = |kind: &str, name: &str, sql: Option<&str>| {
            (kind.to_string(), name.to_string(), sql.map(str::to_string))
        };
        let shadows = shadow_tables_of(vec![
            row(
                "table",
                "rt",
                Some("CREATE VIRTUAL TABLE rt USING rtree(id, x0, x1)"),
            ),
            row(
                "table",
                "RT_node",
                Some("CREATE VIRTUAL TABLE RT_node USING fts5(a)"),
            ),
            row(
                "view",
                "Rt_Parent",
                Some("CREATE VIEW Rt_Parent AS SELECT 1"),
            ),
            row(
                "table",
                "rt_rowid",
                Some("CREATE TABLE \"rt_rowid\"(rowid, nodeno)"),
            ),
            row("table", "plain", None),
        ]);
        assert!(!shadows.contains("rt_node") && !shadows.contains("rt_parent"));
        assert!(shadows.contains("rt_rowid"));
        assert!(shadows.contains("rt_node_data") && shadows.contains("rt_node_idx"));
    }

    /// A module that is not in the whitelist has no shadow tables a read may write, however it is
    /// spelled, and a comment or a quote cannot make a table another module's.
    #[test]
    fn a_module_that_is_not_listed_has_no_shadow_tables() {
        let rows = |sqls: &[&str]| -> Vec<(String, String, Option<String>)> {
            sqls.iter()
                .enumerate()
                .map(|(i, sql)| ("table".to_string(), format!("t{i}"), Some(sql.to_string())))
                .collect()
        };
        for sql in [
            "CREATE VIRTUAL TABLE t0 USING fts5vocab(ft, 'row')",
            "CREATE VIRTUAL TABLE t0 USING fts3tokenize(simple)",
            "CREATE VIRTUAL TABLE t0 USING dbstat",
            "CREATE VIRTUAL TABLE t0 USING mymodule(a, b)",
            "CREATE VIRTUAL TABLE t0 USING rtree_x(a)",
            "CREATE VIRTUAL TABLE t0 USING \"fts5vocab\"(ft, 'row')",
            "CREATE VIRTUAL TABLE t0/*a USING rtree*/ USING fts5vocab(ft,'row')",
            "CREATE VIRTUAL TABLE t0--a USING fts5\n USING fts3tokenize",
            "CREATE VIRTUAL TABLE t0 USING",
            "CREATE VIRTUAL TABLE t0",
            "CREATE VIRTUAL TABLE t0\u{1c}USING rtree(a)",
        ] {
            assert_eq!(shadow_tables_of(rows(&[sql])), set(&[]), "{sql}");
        }
        // and the listed ones, spelled in the ways that used to over-refuse
        for sql in [
            "CREATE VIRTUAL TABLE t0 USING \"rtree\"(id, a, b)",
            "CREATE VIRTUAL TABLE t0 USING [rtree](id, a, b)",
            "CREATE VIRTUAL TABLE t0 /*c*/ USING /*c*/ rtree(id, a, b)",
        ] {
            assert_eq!(
                shadow_tables_of(rows(&[sql])),
                set(&["t0_node", "t0_rowid", "t0_parent"]),
                "{sql}"
            );
        }
    }

    /// The suffix list is checked against SQLite itself: create each module's table and compare
    /// the shadow tables predicted with the tables SQLite created. For the default options they
    /// are equal; an option can only make SQLite create fewer.
    #[test]
    fn the_predicted_shadow_tables_are_the_ones_sqlite_creates() {
        let created = |conn: &Connection| -> HashSet<String> {
            let mut stmt = conn
                .prepare("SELECT name FROM sqlite_master WHERE type = 'table' AND sql NOT LIKE 'CREATE VIRTUAL TABLE%'")
                .unwrap();
            stmt.query_map([], |r| r.get::<_, String>(0))
                .unwrap()
                .map(Result::unwrap)
                .collect()
        };
        for (sql, exactly) in [
            ("CREATE VIRTUAL TABLE v USING rtree(id, x0, x1)", true),
            ("CREATE VIRTUAL TABLE v USING rtree_i32(id, x0, x1)", true),
            ("CREATE VIRTUAL TABLE v USING fts5(c)", true),
            ("CREATE VIRTUAL TABLE v USING fts4(c)", true),
            ("CREATE VIRTUAL TABLE v USING fts3(c)", true),
            ("CREATE VIRTUAL TABLE v USING fts5(c, content='')", false),
            ("CREATE VIRTUAL TABLE v USING fts5(c, columnsize=0)", false),
            (
                "CREATE VIRTUAL TABLE v USING fts5(c, content='t', content_rowid='id')",
                false,
            ),
            ("CREATE VIRTUAL TABLE v USING fts4(c, content='')", false),
            ("CREATE VIRTUAL TABLE v USING fts4(c, content='t')", false),
            (
                "CREATE VIRTUAL TABLE v USING fts4(c, matchinfo=fts3)",
                false,
            ),
            ("CREATE VIRTUAL TABLE v USING fts4(c, notindexed=c)", false),
            (
                "CREATE VIRTUAL TABLE v USING fts3(c, tokenize=porter)",
                false,
            ),
        ] {
            let conn = Connection::open_in_memory().unwrap();
            conn.execute_batch("CREATE TABLE t (id INTEGER PRIMARY KEY, c);")
                .unwrap();
            conn.execute_batch(sql).unwrap();
            let (predicted, actual) = (shadow_table_names(&conn), created(&conn));
            let actual: HashSet<String> = actual.into_iter().filter(|n| n != "t").collect();
            assert!(
                actual.is_subset(&predicted),
                "{sql}: {actual:?} vs {predicted:?}"
            );
            if exactly {
                assert_eq!(predicted, actual, "{sql}");
            }
        }
        // a module with no shadow tables creates none
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch(
            "CREATE VIRTUAL TABLE ft USING fts5(c); \
             CREATE VIRTUAL TABLE fv USING fts5vocab(ft, 'row'); \
             CREATE VIRTUAL TABLE tk USING fts3tokenize(simple); \
             CREATE VIRTUAL TABLE ds USING dbstat;",
        )
        .unwrap();
        let ft: HashSet<String> = ["data", "idx", "content", "docsize", "config"]
            .iter()
            .map(|s| format!("ft_{s}"))
            .collect();
        assert_eq!(shadow_table_names(&conn), ft);
        assert_eq!(created(&conn), ft);
    }

    #[test]
    fn the_module_is_read_from_the_stored_statement() {
        for (sql, module) in [
            ("CREATE VIRTUAL TABLE F5 USING fts5(a)", Some("fts5")),
            ("CREATE VIRTUAL TABLE \"a b\" USING fts5(a)", Some("fts5")),
            (
                "CREATE VIRTUAL TABLE q USING   rtree (id,x0,x1)",
                Some("rtree"),
            ),
            ("CREATE VIRTUAL TABLE [x] using FTS4(a)", Some("fts4")),
            (
                "create virtual table `x y` USING rtree_i32(a)",
                Some("rtree_i32"),
            ),
            (
                "CREATE VIRTUAL TABLE \"a\"\"b\" USING rtree_i32(a)",
                Some("rtree_i32"),
            ),
            // a comment after the name is not part of it, and hides nothing
            (
                "CREATE VIRTUAL TABLE x/*a USING rtree*/ USING fts5vocab(fv,'row')",
                Some("fts5vocab"),
            ),
            (
                "CREATE VIRTUAL TABLE y--a USING fts5\n USING fts3tokenize",
                Some("fts3tokenize"),
            ),
            (
                "CREATE VIRTUAL TABLE /*c*/ z -- c\n USING /*d*/ rtree(a)",
                Some("rtree"),
            ),
            ("CREATE VIRTUAL TABLE z USING/*d*/rtree(a)", Some("rtree")),
            ("CREATE VIRTUAL TABLE z /* USING rtree", None),
            ("CREATE VIRTUAL TABLE z -- USING rtree", None),
            // a quoted module is the module
            ("CREATE VIRTUAL TABLE x USING \"rtree\"(a)", Some("rtree")),
            ("CREATE VIRTUAL TABLE x USING [rtree](a)", Some("rtree")),
            ("CREATE VIRTUAL TABLE x USING `RTree`(a)", Some("rtree")),
            ("CREATE VIRTUAL TABLE x USING 'fts5'(a)", Some("fts5")),
            ("CREATE VIRTUAL TABLE x USING \"\"(a)", None),
            // whitespace is SQLite's five characters, not Python's or Rust's wider sets
            ("CREATE VIRTUAL TABLE\u{1c}x USING rtree(a)", None),
            ("CREATE VIRTUAL TABLE x\u{1c}USING rtree(a)", None),
            ("CREATE VIRTUAL TABLE x USING\u{1c}rtree(a)", None),
            (
                "CREATE VIRTUAL TABLE x\u{c} USING\u{c}rtree(a)",
                Some("rtree"),
            ),
            ("CREATE VIRTUAL TABLE x USING rtree\u{1c}(a)", Some("rtree")),
            ("CREATE VIRTUAL TABLE \"x\"\u{85}USING rtree(a)", None),
            ("CREATE VIRTUAL TABLE \"x\"\u{a0}USING rtree(a)", None),
            ("CREATE VIRTUAL TABLE \"x\"\u{2028}USING rtree(a)", None),
            ("CREATE VIRTUAL TABLE \"x\"\u{1c}USING rtree(a)", None),
            (
                "CREATE VIRTUAL TABLE x USING r\u{130}tree(a)",
                Some("r\u{130}tree"),
            ),
            ("CR\u{130}ATE VIRTUAL TABLE x USING rtree(a)", None),
            ("CREATE VIRTUAL TABLE x USINGfts5", None),
            ("CREATE VIRTUAL TABLE x USING", None),
            ("CREATE VIRTUAL TABLE \"x USING fts5(a)", None),
            ("CREATE TABLE x (a)", None),
            ("", None),
        ] {
            assert_eq!(using_module(sql).as_deref(), module, "{sql}");
        }
    }

    /// The decision is `first action is a SELECT` AND `the table written is a shadow table of a
    /// virtual table the schema declares`. Without the second, an rtree read is a write to tables
    /// no virtual table owns and is refused: judging only the first action (a SELECT) would
    /// accept it. With both, the read is accepted: refusing it is the over-refusal.
    #[test]
    fn an_rtree_read_is_accepted_only_for_a_declared_virtual_tables_shadow_tables() {
        let dir = tempfile::tempdir().unwrap();
        let db = rtree_db(dir.path());

        assert_eq!(run(&db, "SELECT count(*) FROM rt", None), (Some(2), None));
        assert_eq!(
            run(&db, "SELECT count(*) FROM rt", Some(set(&[]))),
            (None, Some(REFUSE_STATEMENT)),
            "no declared virtual table owns rt_node, so the write is a real write"
        );
        assert_eq!(
            run(
                &db,
                "SELECT count(*) FROM rt",
                Some(set(&["other_node", "other_rowid", "other_parent"]))
            ),
            (None, Some(REFUSE_STATEMENT)),
            "rt_node is not a shadow table of `other`"
        );
    }

    #[test]
    fn only_a_shadow_table_in_the_main_database_is_a_virtual_table_write() {
        let shadows = set(&["rt_node", "rt_parent", "ft_data"]);
        assert!(is_virtual_table_write(&shadows, "rt_node", Some("main")));
        assert!(is_virtual_table_write(&shadows, "RT_Parent", Some("main")));
        assert!(is_virtual_table_write(&shadows, "ft_data", Some("main")));
        assert!(!is_virtual_table_write(&shadows, "rt", Some("main")));
        assert!(!is_virtual_table_write(&shadows, "rt_aux", Some("main")));
        assert!(!is_virtual_table_write(&shadows, "t", Some("main")));
        assert!(!is_virtual_table_write(
            &shadows,
            "sqlite_master",
            Some("main")
        ));
        assert!(!is_virtual_table_write(&shadows, "rt_node", Some("temp")));
        assert!(!is_virtual_table_write(&shadows, "rt_node", Some("aux")));
        assert!(!is_virtual_table_write(&shadows, "rt_node", None));
        assert!(!is_virtual_table_write(&set(&[]), "rt_node", Some("main")));
    }

    #[test]
    fn insert_update_and_delete_name_their_table_and_nothing_else_does() {
        assert_eq!(
            written_table(&AuthAction::Insert { table_name: "a" }),
            Some("a")
        );
        assert_eq!(
            written_table(&AuthAction::Delete { table_name: "b" }),
            Some("b")
        );
        assert_eq!(
            written_table(&AuthAction::Update {
                table_name: "c",
                column_name: "x"
            }),
            Some("c")
        );
        assert_eq!(
            written_table(&AuthAction::Unknown {
                code: ffi::SQLITE_DELETE,
                arg1: Some("d"),
                arg2: Some("main")
            }),
            Some("d")
        );
        assert_eq!(written_table(&AuthAction::Select), None);
        assert_eq!(written_table(&AuthAction::Recursive), None);
    }
}
