//! The advisories a close result carries, as far as they are a function of the authority
//! database and the work order's `.planning` directory.
//!
//! None of these blocks a close; each says something the operator is owed at the moment a
//! work order is declared done. This ports:
//!
//! - `core/gates/merge_readiness.py`: `verdict_state` (the stored review verdict, classified),
//!   `execution_caveat`, `work_order_execution_caveat` and `work_order_attachment_pressure`
//!   (the `test_execution_warning` and `attachment_pressure` keys of the close result);
//! - `core/work_orders/verify_persist.py`: `read_unverified_ledger` (authority first, the
//!   newer of the two copies wins) and, from `close_main.py`, `_ledger_verdict_mismatch` and
//!   the keys the ledger adds to the result (`unverified_risk_fields`: `unverified_risks`,
//!   `unverified_risks_note`);
//! - `core/gates/deterministic_evidence.py`: `acceptance_criteria_determinism` and the
//!   `prose_only_criteria` / `criteria_coverage` keys built from it.
//!
//! Every reader takes the planning root as an `Option`: `None` is a process with no project
//! directory, and the `.planning` copies are then not consulted.
//!
//! # Not ported
//!
//! - `merge_readiness()` (the branch-to-work-order lookup and its advice sentences): a merge
//!   check, not part of a close.
//! - `close_continuation._apply_report_only_continuation`: it only fires after an inline
//!   `verify`, and the Rust close never runs one (it refuses instead), so there is nothing for
//!   it to report.
//! - `main_ci_warning`: it belongs with the CI reader.
//!
//! # Where Python raises
//!
//! Python swallows most failures here into "no advisory". An error of the port's own
//! (`AuthorityError::Unsupported`, a value it refuses rather than guesses) takes the same
//! branch Python's exception would. `verdict_state` itself returns `Err` where Python raises
//! (`verdict_evidence` on a verdict whose `summary` is not text), and the callers that
//! swallow it do so here too.

use std::path::{Path, PathBuf};

use rusqlite::Connection;
use serde_json::{json, Map, Number, Value};

use crate::artifacts::{artifact_with_envelope, get_wo_artifact_envelope};
use crate::close_gates::{check_lines, read_wo_tasks, sql_str, sql_truthy, verdict_evidence, Task};
use crate::error::{py_exception_class, py_message, AuthorityError, Result};
use crate::pyjson::{self, LoadError, PyJson};
use crate::pytext;

/// `_UNVERIFIED_LEDGER_FILENAME`.
pub const UNVERIFIED_LEDGER_FILENAME: &str = "unverified-risks.json";

/// A Python exception the port reproduces by name, for the places Python prints
/// `f"{type(exc).__name__}: {exc}"`.
#[derive(Debug, Clone, PartialEq)]
pub struct Raised {
    pub class: String,
    pub message: String,
}

impl Raised {
    fn new(class: &str, message: impl Into<String>) -> Raised {
        Raised {
            class: class.to_string(),
            message: message.into(),
        }
    }
}

impl From<AuthorityError> for Raised {
    fn from(e: AuthorityError) -> Raised {
        match e {
            AuthorityError::Sqlite(e) => Raised::new(py_exception_class(&e), py_message(&e)),
            other => Raised::new("Unsupported", other.to_string()),
        }
    }
}

/// `s[:n]` by code points.
fn head(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}

fn unsupported<T>(why: impl Into<String>) -> Result<T> {
    Err(AuthorityError::Unsupported(why.into()))
}

/// A parsed JSON value as the `serde_json` value Python's `json.dumps` would write.
pub fn to_value(v: &PyJson) -> Result<Value> {
    Ok(match v {
        PyJson::Null => Value::Null,
        PyJson::Bool(b) => Value::Bool(*b),
        PyJson::Int(digits) => {
            if let Ok(i) = digits.parse::<i64>() {
                json!(i)
            } else if let Ok(u) = digits.parse::<u64>() {
                json!(u)
            } else {
                return unsupported("an integer wider than 64 bits");
            }
        }
        PyJson::Float(f) => match Number::from_f64(*f) {
            Some(n) => Value::Number(n),
            None => return unsupported("a NaN or infinite number"),
        },
        PyJson::Str(s) => Value::String(s.clone()),
        PyJson::List(items) => Value::Array(items.iter().map(to_value).collect::<Result<_>>()?),
        PyJson::Dict(items) => {
            let mut map = Map::new();
            for (k, item) in items {
                map.insert(k.clone(), to_value(item)?);
            }
            Value::Object(map)
        }
    })
}

// ---------------------------------------------------------------------------------------
// merge_readiness: the stored verdict, classified
// ---------------------------------------------------------------------------------------

/// What `verdict_state` answered: the document Python returns, and the two values the
/// callers read back out of it as parsed JSON.
#[derive(Debug, Clone)]
pub struct VerdictState {
    /// `{work_order_id, state, summary, reason, generator[, execution][, attachment_pressure]}`
    /// in Python's key order.
    pub doc: Value,
    pub execution: Option<PyJson>,
    pub attachment_pressure: Option<PyJson>,
}

impl VerdictState {
    pub fn state(&self) -> &str {
        self.doc["state"].as_str().unwrap_or("")
    }
}

/// `merge_readiness.verdict_state`: the work order's stored review verdict, classified for a
/// merge decision. `Err` is where Python raises (a verdict whose `summary` is not text).
pub fn verdict_state(
    conn: &Connection,
    work_order_id: &str,
    planning_root: Option<&Path>,
) -> Result<VerdictState> {
    let mut doc = Map::new();
    doc.insert("work_order_id".into(), json!(work_order_id));
    doc.insert("state".into(), json!("absent"));
    doc.insert("summary".into(), Value::Null);
    doc.insert("reason".into(), Value::Null);
    doc.insert("generator".into(), Value::Null);
    let finish = |doc: Map<String, Value>, execution, pressure| {
        Ok(VerdictState {
            doc: Value::Object(doc),
            execution,
            attachment_pressure: pressure,
        })
    };

    let (raw, envelope) =
        match artifact_with_envelope(conn, work_order_id, "review_verdict", planning_root) {
            Ok(found) => found,
            Err(e) => {
                let raised = artifact_failure(e, work_order_id, "review_verdict", planning_root);
                doc.insert("state".into(), json!("unreadable"));
                doc.insert(
                    "reason".into(),
                    json!(head(
                        &format!("verdict unreadable: {}: {}", raised.class, raised.message),
                        200
                    )),
                );
                return finish(doc, None, None);
            }
        };

    let Some(raw) = raw else {
        doc.insert(
            "reason".into(),
            json!("no review verdict stored \u{2014} verify has not run for this work order"),
        );
        return finish(doc, None, None);
    };
    let generator = envelope
        .as_ref()
        .and_then(|e| e.get("generator"))
        .filter(|g| g.truthy());
    let Some(generator) = generator else {
        // Same rule the independent_review gate applies: an envelope-less verdict is
        // hand-written or pre-provenance, and either way is not a certified review.
        doc.insert(
            "reason".into(),
            json!("stored verdict carries no provenance envelope (hand-written or legacy)"),
        );
        return finish(doc, None, None);
    };
    doc.insert("generator".into(), to_value(generator)?);

    let verdict = match pyjson::loads(&raw) {
        Ok(v) => v,
        Err(LoadError::Decode(e)) => {
            doc.insert("state".into(), json!("unreadable"));
            doc.insert(
                "reason".into(),
                json!(head(&format!("stored verdict is not valid JSON: {e}"), 200)),
            );
            return finish(doc, None, None);
        }
        Err(other) => return unsupported(other.to_string()),
    };
    if !verdict.is_dict() {
        doc.insert("state".into(), json!("unreadable"));
        doc.insert(
            "reason".into(),
            json!("stored verdict is not a JSON object"),
        );
        return finish(doc, None, None);
    }

    let (summary, findings) = verdict_evidence(&verdict)?;
    doc.insert(
        "summary".into(),
        if summary.is_empty() {
            Value::Null
        } else {
            json!(summary)
        },
    );
    // A STRUCTURED SIGNAL, NOT A KEYWORD IN PROSE: an `unreviewable` key, or a summary that
    // OPENS with its own warning phrase. A prefix, not a substring.
    if verdict.get("unreviewable").is_some_and(PyJson::truthy)
        || summary
            .to_lowercase()
            .starts_with("independent review unreviewable")
    {
        doc.insert("state".into(), json!("unreviewable"));
        doc.insert(
            "reason".into(),
            json!(if summary.is_empty() {
                "verify could not judge the work"
            } else {
                summary.as_str()
            }),
        );
        return finish(doc, None, None);
    }

    let mut execution = None;
    if let Some(exec) = verdict.get("test_execution").filter(|e| e.is_dict()) {
        doc.insert("execution".into(), to_value(exec)?);
        execution = Some(exec.clone());
    }
    let mut pressure = None;
    if let Some(p) = verdict.get("attachment_pressure").filter(|p| p.truthy()) {
        doc.insert("attachment_pressure".into(), to_value(p)?);
        pressure = Some(p.clone());
    }

    if verdict.get("passed") == Some(&PyJson::Bool(true)) {
        doc.insert("state".into(), json!("passed"));
        return finish(doc, execution, pressure);
    }
    if summary.is_empty() && findings.is_empty() {
        // An empty record is not a judgement.
        doc.insert("state".into(), json!("unreviewable"));
        doc.insert(
            "reason".into(),
            json!("verdict says passed=False but carries no summary and no reasons"),
        );
        return finish(doc, execution, pressure);
    }
    doc.insert("state".into(), json!("failed"));
    let reason = if summary.is_empty() {
        head(
            &findings
                .iter()
                .map(PyJson::py_str)
                .collect::<Vec<_>>()
                .join("; "),
            300,
        )
    } else {
        summary
    };
    doc.insert("reason".into(), json!(reason));
    finish(doc, execution, pressure)
}

/// The Python exception behind a failed `artifact_with_envelope`. The disk read reports a bad
/// byte as an `Unsupported` refusal; Python's is a `UnicodeDecodeError` with its own text, so
/// the file is read again for the exact words.
fn artifact_failure(
    err: AuthorityError,
    work_order_id: &str,
    kind: &str,
    planning_root: Option<&Path>,
) -> Raised {
    if let (AuthorityError::Unsupported(_), Some(root), Some(file)) =
        (&err, planning_root, crate::artifacts::kind_filename(kind))
    {
        let path = root.join("work-orders").join(work_order_id).join(file);
        if let Err(raised) = read_text_py(&path) {
            return raised;
        }
    }
    Raised::from(err)
}

/// `execution_caveat`: one sentence for a verdict that certified by reading rather than by
/// running, or `None`.
pub fn execution_caveat(execution: Option<&PyJson>, checks_ran_here: bool) -> Option<String> {
    let execution = execution.filter(|e| e.is_dict())?;
    let basis = execution.get("basis").and_then(PyJson::as_str);
    if basis == Some("none_registered") {
        return Some(
            "This work order registers no TEST-CHECK, so its review certified by reading the \
             code, not by running it. Nothing was executed."
                .to_string(),
        );
    }
    if basis == Some("not_run_at_verify") && !checks_ran_here {
        let registered = execution
            .get("registered")
            .map(PyJson::py_str)
            .unwrap_or_else(|| "None".into());
        return Some(format!(
            "{registered} TEST-CHECK(s) are registered but none ran during verify, so the review \
             is not execution-backed yet."
        ));
    }
    None
}

/// `work_order_execution_caveat`: the caveat for a work order's stored verdict, or `None`. An
/// advisory never breaks its caller, so a verdict that cannot be read gives `None`.
pub fn work_order_execution_caveat(
    conn: &Connection,
    work_order_id: &str,
    planning_root: Option<&Path>,
    checks_ran_here: bool,
) -> Option<String> {
    let info = verdict_state(conn, work_order_id, planning_root).ok()?;
    execution_caveat(info.execution.as_ref(), checks_ran_here)
}

/// `work_order_attachment_pressure`: the attach-loop pressure note from the stored verdict.
pub fn work_order_attachment_pressure(
    conn: &Connection,
    work_order_id: &str,
    planning_root: Option<&Path>,
) -> Option<String> {
    let info = verdict_state(conn, work_order_id, planning_root).ok()?;
    info.attachment_pressure.map(|p| p.py_str())
}

// ---------------------------------------------------------------------------------------
// The residual-risk ledger
// ---------------------------------------------------------------------------------------

fn is_leap(y: i64) -> bool {
    y % 4 == 0 && (y % 100 != 0 || y % 400 == 0)
}

fn days_in_month(y: i64, m: i64) -> i64 {
    match m {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        _ if is_leap(y) => 29,
        _ => 28,
    }
}

/// Days from 1970-01-01 to a proleptic Gregorian date.
fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let mp = (m + 9) % 12;
    let doy = (153 * mp + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

fn digits(b: &[u8], from: usize, n: usize) -> Option<i64> {
    let slice = b.get(from..from + n)?;
    if !slice.iter().all(u8::is_ascii_digit) {
        return None;
    }
    Some(slice.iter().fold(0, |v, c| v * 10 + i64::from(c - b'0')))
}

/// The extended-format spellings of `datetime.fromisoformat` this port computes: `YYYY-MM-DD`,
/// then optionally one separator character, `HH[:MM[:SS[.f]]]` and a zone (`Z`, `+HH`,
/// `+HH:MM`, `+HH:MM:SS`). Microseconds since the epoch, UTC; `None` for anything else.
fn parse_extended(s: &str) -> Option<i128> {
    let b = s.as_bytes();
    if !s.is_ascii() || b.len() < 10 || b[4] != b'-' || b[7] != b'-' {
        return None;
    }
    let (y, mo, d) = (digits(b, 0, 4)?, digits(b, 5, 2)?, digits(b, 8, 2)?);
    if !(1..=9999).contains(&y)
        || !(1..=12).contains(&mo)
        || !(1..=days_in_month(y, mo)).contains(&d)
    {
        return None;
    }
    let (mut h, mut mi, mut sec, mut micros) = (0i64, 0i64, 0i64, 0i64);
    let mut offset = 0i64;
    if b.len() > 10 {
        let rest = &b[11..];
        let tz_at = rest
            .iter()
            .position(|c| matches!(c, b'Z' | b'+' | b'-'))
            .unwrap_or(rest.len());
        let (time, tz) = rest.split_at(tz_at);
        h = digits(time, 0, 2)?;
        let mut p = 2;
        if time.len() > p {
            if time[p] != b':' {
                return None;
            }
            mi = digits(time, p + 1, 2)?;
            p += 3;
            if time.len() > p {
                if time[p] != b':' {
                    return None;
                }
                sec = digits(time, p + 1, 2)?;
                p += 3;
                if time.len() > p {
                    if time[p] != b'.' && time[p] != b',' {
                        return None;
                    }
                    let frac = &time[p + 1..];
                    if frac.is_empty() || !frac.iter().all(u8::is_ascii_digit) {
                        return None;
                    }
                    for k in 0..6 {
                        micros = micros * 10 + frac.get(k).map_or(0, |c| i64::from(c - b'0'));
                    }
                }
            }
        }
        if h > 23 || mi > 59 || sec > 59 {
            return None;
        }
        match tz {
            [] | [b'Z'] => {}
            [sign @ (b'+' | b'-'), zone @ ..] => {
                let zh = digits(zone, 0, 2)?;
                let mut zm = 0;
                let mut zs = 0;
                if zone.len() > 2 {
                    if zone[2] != b':' {
                        return None;
                    }
                    zm = digits(zone, 3, 2)?;
                    if zone.len() > 5 {
                        if zone[5] != b':' || zone.len() != 8 {
                            return None;
                        }
                        zs = digits(zone, 6, 2)?;
                    } else if zone.len() != 5 {
                        return None;
                    }
                }
                offset = zh * 3600 + zm * 60 + zs;
                if offset >= 86_400 {
                    return None;
                }
                if *sign == b'-' {
                    offset = -offset;
                }
            }
            _ => return None,
        }
    }
    let secs = days_from_civil(y, mo, d) * 86_400 + h * 3600 + mi * 60 + sec - offset;
    Some(i128::from(secs) * 1_000_000 + i128::from(micros))
}

/// `datetime.fromisoformat(s)` (a naive result read as UTC), as microseconds since the epoch.
/// `Ok(None)` is Python's `ValueError`; `Err` is a spelling Python accepts and this port does
/// not compute, which is refused rather than guessed at.
fn fromisoformat_micros(s: &str) -> Result<Option<i128>> {
    if let Some(v) = parse_extended(s) {
        return Ok(Some(v));
    }
    let as_python_sees_it = if let Some(stem) = s.strip_suffix('Z') {
        format!("{stem}+00:00")
    } else {
        s.to_string()
    };
    if ds_events::validator::fromisoformat_ok(&as_python_sees_it) {
        return unsupported(format!(
            "{}: a datetime.fromisoformat spelling this port does not compute",
            pytext::repr_str(s)
        ));
    }
    Ok(None)
}

/// A file's modification time as `datetime.fromtimestamp(st_mtime, UTC)`, in microseconds.
fn mtime_micros(path: &Path) -> Option<i128> {
    let modified = std::fs::metadata(path).ok()?.modified().ok()?;
    Some(match modified.duration_since(std::time::UNIX_EPOCH) {
        Ok(after) => (after.as_nanos() as i128 + 500) / 1000,
        Err(before) => -((before.duration().as_nanos() as i128 + 500) / 1000),
    })
}

/// The text of a `UnicodeDecodeError` for UTF-8 input.
fn utf8_error_text(bytes: &[u8], err: &std::str::Utf8Error) -> String {
    let start = err.valid_up_to();
    let (end, reason) = match err.error_len() {
        None => (bytes.len() - 1, "unexpected end of data"),
        Some(n) => {
            let lead = bytes[start];
            let reason = if (0xC2..=0xF4).contains(&lead) {
                "invalid continuation byte"
            } else {
                "invalid start byte"
            };
            (start + n - 1, reason)
        }
    };
    if start == end {
        format!(
            "'utf-8' codec can't decode byte 0x{:02x} in position {start}: {reason}",
            bytes[start]
        )
    } else {
        format!("'utf-8' codec can't decode bytes in position {start}-{end}: {reason}")
    }
}

/// `Path.read_text(encoding="utf-8")`: an `OSError` is `Ok(Err(text))` (Python's callers
/// catch it), a bad byte is the `UnicodeDecodeError` that propagates.
fn read_text_py(path: &Path) -> std::result::Result<std::result::Result<String, String>, Raised> {
    let bytes = match std::fs::read(path) {
        Ok(b) => b,
        Err(e) => return Ok(Err(e.to_string())),
    };
    match std::str::from_utf8(&bytes) {
        Ok(text) => Ok(Ok(text.replace("\r\n", "\n").replace('\r', "\n"))),
        Err(e) => Err(Raised::new(
            "UnicodeDecodeError",
            utf8_error_text(&bytes, &e),
        )),
    }
}

fn ledger_path(planning_root: &Path, work_order_id: &str) -> PathBuf {
    planning_root
        .join("work-orders")
        .join(work_order_id)
        .join(UNVERIFIED_LEDGER_FILENAME)
}

fn unreadable_ledger(why: String) -> PyJson {
    PyJson::Dict(vec![
        ("unreadable".into(), PyJson::Str(why)),
        ("unverified".into(), PyJson::List(Vec::new())),
    ])
}

/// `read_unverified_ledger`: the ledger from the authority or the disk (whichever is newer),
/// `None` when no analysis ever wrote one, and `{unreadable, unverified: []}` when one exists
/// and cannot be read: corrupt and absent are different facts.
pub fn read_unverified_ledger(
    conn: &Connection,
    work_order_id: &str,
    planning_root: Option<&Path>,
) -> std::result::Result<Option<PyJson>, Raised> {
    let disk = planning_root.map(|root| ledger_path(root, work_order_id));
    let disk_is_file = disk.as_ref().is_some_and(|d| d.is_file());
    let (mut raw, envelope) =
        get_wo_artifact_envelope(conn, work_order_id, "report", "unverified_risks")?;
    let mut source = "authority";

    // NEWEST WINS, not authority-first: a run whose authority write landed, followed by a run
    // whose write no-opped under verify's own transaction lock, leaves a newer ledger on disk
    // behind an older one in the authority. A missing timestamp on either side loses to a
    // known one.
    if raw.is_some() && disk_is_file {
        let disk = disk.as_ref().expect("a file was found");
        let mut authority_at = None;
        if let Some(created) = envelope
            .as_ref()
            .and_then(|e| e.get("created_at"))
            .filter(|c| c.truthy())
        {
            authority_at = fromisoformat_micros(&created.py_str())?;
        }
        let disk_at = mtime_micros(disk);
        if let Some(disk_at) = disk_at {
            if authority_at.is_none_or(|a| disk_at > a) {
                raw = None;
                source = "disk";
            }
        }
    }

    let text = match raw {
        Some(text) => text,
        None => {
            if !disk_is_file {
                return Ok(None);
            }
            source = "disk";
            match read_text_py(disk.as_ref().expect("a file was found"))? {
                Ok(text) => text,
                Err(why) => {
                    return Ok(Some(unreadable_ledger(format!(
                        "{source} ledger unreadable: {why}"
                    ))))
                }
            }
        }
    };
    let parsed = match pyjson::loads(&text) {
        Ok(v) => v,
        Err(LoadError::Decode(e)) => {
            return Ok(Some(unreadable_ledger(format!(
                "{source} ledger is not valid JSON: {e}"
            ))))
        }
        Err(other) => return Err(Raised::new("Unsupported", other.to_string())),
    };
    if !parsed.is_dict() {
        return Ok(Some(unreadable_ledger(format!(
            "{source} ledger is not a JSON object"
        ))));
    }
    Ok(Some(parsed))
}

/// `close_main._ledger_verdict_mismatch`: the note text when the ledger came from a DIFFERENT
/// verify run than the stored verdict, else an empty string. Silent whenever the comparison
/// cannot be made, and never fails: it decorates an advisory note.
pub fn ledger_verdict_mismatch(
    ledger: &PyJson,
    conn: &Connection,
    work_order_id: &str,
    planning_root: Option<&Path>,
) -> String {
    mismatch_inner(ledger, conn, work_order_id, planning_root).unwrap_or_default()
}

fn mismatch_inner(
    ledger: &PyJson,
    conn: &Connection,
    work_order_id: &str,
    planning_root: Option<&Path>,
) -> Option<String> {
    let ledger_at = ledger
        .get("verified_at")?
        .as_str()
        .filter(|s| !s.is_empty())?;
    let (mut raw, _) = get_wo_artifact_envelope(conn, work_order_id, "review_verdict", "").ok()?;
    if raw.is_none() {
        let disk = planning_root?
            .join("work-orders")
            .join(work_order_id)
            .join("review-verdict.json");
        if disk.is_file() {
            raw = read_text_py(&disk).ok()?.ok();
        }
    }
    let raw = raw.filter(|r| !r.is_empty())?;
    let mut payload = pyjson::loads(&raw).ok()?;
    // An enveloped artifact carries the verdict as a JSON string in `content`.
    if let Some(PyJson::Str(inner)) = payload.get("content") {
        payload = pyjson::loads(inner).ok()?;
    }
    if !payload.is_dict() {
        return None;
    }
    let pick = |k: &str| payload.get(k).filter(|v| v.truthy());
    let verdict_at = pick("completed_at").or_else(|| pick("verified_at"))?;
    let verdict_at = verdict_at.as_str().filter(|s| !s.is_empty())?;
    if verdict_at == ledger_at {
        return None;
    }
    Some(format!(
        " NOTE: this residual-risk list is from a different verify run than the stored verdict \
         (ledger {ledger_at}, verdict {verdict_at}) \u{2014} one of the two writes did not \
         complete. Re-run `ds work-order verify` so both describe the same run."
    ))
}

/// `len(x)` of a parsed JSON value, `TypeError` for one with no length.
fn py_len(v: &PyJson) -> std::result::Result<usize, Raised> {
    match v {
        PyJson::Str(s) => Ok(s.chars().count()),
        PyJson::List(items) => Ok(items.len()),
        PyJson::Dict(items) => Ok(items.len()),
        PyJson::Int(_) => Err(Raised::new(
            "TypeError",
            "object of type 'int' has no len()",
        )),
        PyJson::Float(_) => Err(Raised::new(
            "TypeError",
            "object of type 'float' has no len()",
        )),
        PyJson::Bool(_) => Err(Raised::new(
            "TypeError",
            "object of type 'bool' has no len()",
        )),
        PyJson::Null => Err(Raised::new(
            "TypeError",
            "object of type 'NoneType' has no len()",
        )),
    }
}

/// `close_main.unverified_risk_fields`: the `(key, value)` pairs the work order's UNVERIFIED
/// risk ledger adds to a close result, in order. Never fails: a failed read is reported in
/// `unverified_risks_note`, not swallowed.
pub fn unverified_risk_fields(
    conn: &Connection,
    work_order_id: &str,
    planning_root: Option<&Path>,
) -> Vec<(String, Value)> {
    let mut fields: Vec<(String, Value)> = Vec::new();
    let outcome = surface_ledger(conn, work_order_id, planning_root, &mut fields);
    if let Err(raised) = outcome {
        let note = Value::String(format!(
            "residual-risk ledger surfacing failed: {}: {}",
            raised.class,
            head(&raised.message, 200)
        ));
        set_field(&mut fields, "unverified_risks_note", note);
    }
    fields
}

/// `result[key] = value`: an assignment keeps the key's first position.
fn set_field(fields: &mut Vec<(String, Value)>, key: &str, value: Value) {
    match fields.iter_mut().find(|(k, _)| k == key) {
        Some(slot) => slot.1 = value,
        None => fields.push((key.to_string(), value)),
    }
}

fn surface_ledger(
    conn: &Connection,
    work_order_id: &str,
    planning_root: Option<&Path>,
    fields: &mut Vec<(String, Value)>,
) -> std::result::Result<(), Raised> {
    let Some(ledger) = read_unverified_ledger(conn, work_order_id, planning_root)? else {
        return Ok(());
    };
    if let Some(why) = ledger.get("unreadable").filter(|u| u.truthy()) {
        // A ledger that exists but cannot be read is NOT zero residual risk.
        set_field(
            fields,
            "unverified_risks_note",
            json!(format!(
                "residual-risk ledger could not be read \u{2014} {}. Re-run: ds work-order verify \
                 {work_order_id}",
                why.py_str()
            )),
        );
    } else if let Some(risks) = ledger.get("unverified").filter(|u| u.truthy()) {
        set_field(fields, "unverified_risks", to_value(risks)?);
        let partial = if ledger.get("truncated").is_some_and(PyJson::truthy) {
            " The analysis was PARTIAL (diff truncated), so this list may be incomplete."
        } else {
            ""
        };
        // PAIRING CHECK: the ledger and the verdict are written to two stores in sequence, so
        // a crash between them pairs run N's ledger with run N-1's verdict.
        let stale_pair = ledger_verdict_mismatch(&ledger, conn, work_order_id, planning_root);
        let count = py_len(risks)?;
        set_field(
            fields,
            "unverified_risks_note",
            json!(format!(
                "{count} worst-case scenario(s) remain UNVERIFIED for this work order \u{2014} \
                 residual risk recorded, not resolved.{partial}{stale_pair}"
            )),
        );
    }
    Ok(())
}

// ---------------------------------------------------------------------------------------
// How much of a close rests on computation
// ---------------------------------------------------------------------------------------

/// `round(x, 3)`, correctly rounded from the binary value as Python does.
fn round3(x: f64) -> f64 {
    format!("{x:.3}").parse().expect("a decimal parses")
}

/// `acceptance_criteria_determinism`: which tasks carry an executable criterion, and which
/// rest on prose. A REPORT, not a verdict. `{total, executable, prose_only, coverage}`.
pub fn acceptance_criteria_determinism(tasks: &[Task]) -> Result<Value> {
    let mut executable = 0usize;
    let mut prose_only: Vec<String> = Vec::new();
    for task in tasks {
        if !check_lines(&task.acceptance_criteria).is_empty() {
            executable += 1;
        } else if sql_truthy(&task.title) {
            prose_only.push(sql_str(&task.title)?);
        } else {
            prose_only.push("(untitled task)".to_string());
        }
    }
    let total = executable + prose_only.len();
    let coverage = if total == 0 {
        Value::Null
    } else {
        match Number::from_f64(round3(executable as f64 / total as f64)) {
            Some(n) => Value::Number(n),
            None => Value::Null,
        }
    };
    Ok(json!({
        "total": total,
        "executable": executable,
        "prose_only": prose_only,
        "coverage": coverage,
    }))
}

/// `close_main.criteria_report_for`: the report over the work order's tasks, `{}` when it
/// cannot be made.
pub fn criteria_report_for(conn: &Connection, work_order_id: &str) -> Value {
    read_wo_tasks(conn, work_order_id)
        .and_then(|tasks| acceptance_criteria_determinism(&tasks))
        .unwrap_or_else(|_| json!({}))
}

/// `close_main.criteria_result_fields`: `prose_only_criteria` and `criteria_coverage`, present
/// only when some criterion is prose.
pub fn criteria_result_fields(report: &Value) -> Vec<(String, Value)> {
    let prose = report.get("prose_only").and_then(Value::as_array);
    match prose {
        Some(items) if !items.is_empty() => vec![
            (
                "prose_only_criteria".to_string(),
                Value::Array(items.clone()),
            ),
            (
                "criteria_coverage".to_string(),
                report.get("coverage").cloned().unwrap_or(Value::Null),
            ),
        ],
        _ => Vec::new(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rounding_matches_pythons_on_exact_ties() {
        // 1/16 is exactly 0.0625: Python's round(0.0625, 3) is 0.062 (ties to even).
        assert_eq!(round3(0.0625), 0.062);
        assert_eq!(round3(0.1875), 0.188);
        assert_eq!(round3(1.0 / 3.0), 0.333);
        assert_eq!(round3(2.0 / 3.0), 0.667);
    }

    #[test]
    fn iso_spellings_are_micros_since_the_epoch() {
        let one = |s: &str| fromisoformat_micros(s).unwrap();
        assert_eq!(one("1970-01-01"), Some(0));
        assert_eq!(one("1970-01-01T00:00:01Z"), Some(1_000_000));
        assert_eq!(one("1970-01-01T01:00:00+01:00"), Some(0));
        assert_eq!(one("1970-01-01T00:00:00.5"), Some(500_000));
        assert_eq!(one("1970-01-01 00:00:00.1234567"), Some(123_456));
        assert_eq!(one("not a date"), None);
        assert_eq!(one("2026-02-30"), None);
        assert_eq!(one("2026-01-01T24:00:00"), None);
        // Valid in Python, not computed here: refused, not guessed.
        assert!(fromisoformat_micros("20260101T000000").is_err());
        assert!(fromisoformat_micros("20260101T000000Z").is_err());
    }

    #[test]
    fn decode_errors_read_as_python_words_them() {
        let text = |bytes: &[u8]| utf8_error_text(bytes, &std::str::from_utf8(bytes).unwrap_err());
        assert_eq!(
            text(b"ab\xff"),
            "'utf-8' codec can't decode byte 0xff in position 2: invalid start byte"
        );
        assert_eq!(
            text(b"\xe2\x82a"),
            "'utf-8' codec can't decode bytes in position 0-1: invalid continuation byte"
        );
        assert_eq!(
            text(b"a\xe2\x82"),
            "'utf-8' codec can't decode bytes in position 1-2: unexpected end of data"
        );
    }
}
