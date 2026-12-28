//! Work-order artifacts and their provenance envelopes.
//!
//! A port of `core/work_orders/artifacts.py` (`set_wo_artifact`, `get_wo_artifact_envelope`,
//! `list_wo_artifacts`, `list_artifacts_by_kind`) and `core/work_orders/artifact_envelope.py`
//! (`wrap`, `unwrap`). The stored text is what the parity test compares: the envelope is
//! `json.dumps(..., indent=2)` with `ensure_ascii`, so a Python reader and a Rust reader see
//! the same bytes, and either can read what the other wrote.
//!
//! Two things Python does around the write are left to the caller because they are not
//! functions of the database: the clock (`now` and the envelope's `created_at` are
//! arguments) and the `git rev-parse HEAD` behind `head_commit_sha` (an argument too, so this
//! crate starts no subprocess). Python's retry loop around a locked database is not ported;
//! the connection's busy timeout is the whole wait.

use std::path::Path;

use rusqlite::{params, Connection, OptionalExtension};

use crate::error::{is_operational, py_exception_class, py_message, AuthorityError, Result};
use crate::pyjson::{self, LoadError, PyJson};
use crate::pytext;

const TABLE: &str = "business_work_order_artifacts";

/// Every kind the table's CHECK accepts (migration 152, extended by 154).
pub const VALID_KINDS: &[&str] = &[
    "api_contract",
    "security_scan",
    "design_audit",
    "review_verdict",
    "context",
    "operator_decision",
    "decision_request",
    "escalation",
    "report",
    "eval",
    "impact_affirmation",
];

/// `ENVELOPE_MARKER` and `ENVELOPE_VERSION`.
pub const ENVELOPE_MARKER: &str = "__ds_envelope__";

/// The provenance a writer stamps on an artifact.
pub struct Provenance<'a> {
    pub generator: &'a str,
    /// `git rev-parse HEAD` of the project, or `None` when there is no repository.
    pub head_commit_sha: Option<&'a str>,
    /// The envelope's `created_at`, in the text `datetime.isoformat()` gives.
    pub created_at: &'a str,
}

/// `artifact_envelope.wrap`: the stored string for `content` under a provenance envelope.
pub fn wrap(content: &str, p: &Provenance<'_>) -> String {
    let sha = match p.head_commit_sha {
        Some(s) => pyjson::dumps_str(s),
        None => "null".to_string(),
    };
    format!(
        "{{\n  \"{ENVELOPE_MARKER}\": 1,\n  \"generator\": {},\n  \"created_at\": {},\n  \
         \"head_commit_sha\": {},\n  \"content\": {}\n}}",
        pyjson::dumps_str(p.generator),
        pyjson::dumps_str(p.created_at),
        sha,
        pyjson::dumps_str(content)
    )
}

fn load_failure(err: LoadError) -> AuthorityError {
    AuthorityError::Unsupported(err.to_string())
}

/// `artifact_envelope.unwrap`: `(content, envelope)` for a stored string. Bare text (not
/// JSON, JSON without the marker, or not an object) is its own content with no envelope.
pub fn unwrap(stored: Option<&str>) -> Result<(Option<String>, Option<PyJson>)> {
    let Some(stored) = stored else {
        return Ok((None, None));
    };
    if !pytext::lstrip(stored).starts_with('{') {
        return Ok((Some(stored.to_string()), None));
    }
    let obj = match pyjson::loads(stored) {
        Ok(obj) => obj,
        Err(LoadError::Decode(_)) => return Ok((Some(stored.to_string()), None)),
        Err(other) => return Err(load_failure(other)),
    };
    let PyJson::Dict(items) = &obj else {
        return Ok((Some(stored.to_string()), None));
    };
    if !items.iter().any(|(k, _)| k == ENVELOPE_MARKER) {
        return Ok((Some(stored.to_string()), None));
    }
    let envelope: Vec<(String, PyJson)> = items
        .iter()
        .filter(|(k, _)| k != "content")
        .cloned()
        .collect();
    let content = match obj.get("content") {
        Some(PyJson::Str(s)) => s.clone(),
        _ => stored.to_string(),
    };
    Ok((Some(content), Some(PyJson::Dict(envelope))))
}

/// `_is_stale_schema`: a schema older than this write, as opposed to a fault.
fn is_stale_schema(err: &rusqlite::Error) -> bool {
    let text = py_message(err).to_lowercase();
    if text.contains("no such table") {
        return true;
    }
    if text.contains("no such column") || text.contains("has no column named") {
        return text.contains("instance_key");
    }
    false
}

/// `set_wo_artifact`: upsert one artifact.
///
/// `Ok(false)` is the documented no-op: the table, or a column or CHECK a later migration
/// adds, is not there yet. Any other database failure is an `Err`, as it is a raise in
/// Python. `now` stamps `created_at` and `updated_at` (`datetime.now(UTC).isoformat()`); with
/// `provenance` the content is wrapped first.
pub fn set_wo_artifact(
    conn: &Connection,
    work_order_id: &str,
    kind: &str,
    content: &str,
    instance_key: &str,
    now: &str,
    provenance: Option<&Provenance<'_>>,
) -> Result<bool> {
    if !VALID_KINDS.contains(&kind) {
        return Err(AuthorityError::Unsupported(format!(
            "unknown artifact kind: {}",
            pytext::repr_str(kind)
        )));
    }
    let stored = match provenance {
        Some(p) => wrap(content, p),
        None => content.to_string(),
    };
    let result = conn.execute(
        &format!(
            "INSERT INTO {TABLE} (work_order_id, kind, instance_key, content, created_at, \
             updated_at) VALUES (?, ?, ?, ?, ?, ?) \
             ON CONFLICT(work_order_id, kind, instance_key) DO UPDATE SET \
             content=excluded.content, updated_at=excluded.updated_at"
        ),
        params![work_order_id, kind, instance_key, stored, now, now],
    );
    match result {
        Ok(_) => Ok(true),
        Err(e) => match py_exception_class(&e) {
            "OperationalError" if is_stale_schema(&e) => Ok(false),
            "IntegrityError" if py_message(&e).contains("CHECK constraint") => Ok(false),
            _ => Err(e.into()),
        },
    }
}

/// `get_wo_artifact_envelope`: `(content, envelope)`, `(None, None)` for an absent row or a
/// missing table.
pub fn get_wo_artifact_envelope(
    conn: &Connection,
    work_order_id: &str,
    kind: &str,
    instance_key: &str,
) -> Result<(Option<String>, Option<PyJson>)> {
    let row = conn
        .query_row(
            &format!(
                "SELECT content FROM {TABLE} WHERE work_order_id=? AND kind=? AND instance_key=?"
            ),
            params![work_order_id, kind, instance_key],
            |r| r.get::<_, String>(0),
        )
        .optional();
    match row {
        Ok(stored) => unwrap(stored.as_deref()),
        Err(e) if is_operational(&e) => Ok((None, None)),
        Err(e) => Err(e.into()),
    }
}

/// `KIND_TO_FILENAME`: the one `.planning/work-orders/<id>/` file a ceremony kind falls back
/// to. The newer kinds are authority-only and have none.
pub fn kind_filename(kind: &str) -> Option<&'static str> {
    match kind {
        "api_contract" => Some("api-contract.md"),
        "security_scan" => Some("security-scan.md"),
        "design_audit" => Some("design-audit.md"),
        "review_verdict" => Some("review-verdict.json"),
        "context" => Some("context.md"),
        "impact_affirmation" => Some("impact-affirmation.md"),
        _ => None,
    }
}

/// Python's text-mode read: UTF-8 (a bad byte raises `UnicodeDecodeError`, here an
/// `Unsupported` error) with `\r\n` and a lone `\r` read as `\n`.
pub fn read_text(path: &Path) -> Result<String> {
    let bytes = std::fs::read(path).map_err(|e| {
        AuthorityError::Unsupported(format!("could not read {}: {e}", path.display()))
    })?;
    let text = String::from_utf8(bytes).map_err(|e| {
        AuthorityError::Unsupported(format!(
            "{} is not valid UTF-8 (Python raises UnicodeDecodeError): {e}",
            path.display()
        ))
    })?;
    Ok(text.replace("\r\n", "\n").replace('\r', "\n"))
}

/// `close_shared._artifact_with_envelope`: the authority first, then the `.planning` copy at
/// `<planning_root>/work-orders/<work_order_id>/<file of the kind>`. `(None, None)` when
/// neither holds it. A legacy bare-text file unwraps to `(text, None)`. With no
/// `planning_root` the disk is not consulted (a caller that has no project directory).
pub fn artifact_with_envelope(
    conn: &Connection,
    work_order_id: &str,
    kind: &str,
    planning_root: Option<&Path>,
) -> Result<(Option<String>, Option<PyJson>)> {
    let (content, envelope) = get_wo_artifact_envelope(conn, work_order_id, kind, "")?;
    if content.is_some() {
        return Ok((content, envelope));
    }
    let Some(root) = planning_root else {
        return Ok((None, None));
    };
    let Some(file) = kind_filename(kind) else {
        return Err(AuthorityError::Unsupported(format!(
            "artifact kind {} has no .planning file (Python raises KeyError)",
            pytext::repr_str(kind)
        )));
    };
    let path = root.join("work-orders").join(work_order_id).join(file);
    if !path.is_file() {
        return Ok((None, None));
    }
    unwrap(Some(&read_text(&path)?))
}

/// `get_wo_artifact`: the content alone.
pub fn get_wo_artifact(
    conn: &Connection,
    work_order_id: &str,
    kind: &str,
    instance_key: &str,
) -> Result<Option<String>> {
    Ok(get_wo_artifact_envelope(conn, work_order_id, kind, instance_key)?.0)
}

/// `list_wo_artifacts`: `(instance_key, content)` of every row of a kind, by instance key.
pub fn list_wo_artifacts(
    conn: &Connection,
    work_order_id: &str,
    kind: &str,
) -> Result<Vec<(String, String)>> {
    let rows = read_rows(
        conn,
        &format!(
            "SELECT instance_key, content FROM {TABLE} WHERE work_order_id=? AND kind=? \
             ORDER BY instance_key"
        ),
        params![work_order_id, kind],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)),
    )?;
    let mut out = Vec::new();
    for (key, stored) in rows {
        out.push((key, unwrap(Some(&stored))?.0.unwrap_or_default()));
    }
    Ok(out)
}

/// `list_artifacts_by_kind`: `(work_order_id, instance_key, content, updated_at)` of one
/// kind across every work order, most recently updated first.
pub fn list_artifacts_by_kind(
    conn: &Connection,
    kind: &str,
) -> Result<Vec<(String, String, String, String)>> {
    let rows = read_rows(
        conn,
        &format!(
            "SELECT work_order_id, instance_key, content, updated_at FROM {TABLE} WHERE kind=? \
             ORDER BY updated_at DESC, work_order_id, instance_key"
        ),
        params![kind],
        |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, String>(3)?,
            ))
        },
    )?;
    let mut out = Vec::new();
    for (wo, key, stored, updated) in rows {
        out.push((
            wo,
            key,
            unwrap(Some(&stored))?.0.unwrap_or_default(),
            updated,
        ));
    }
    Ok(out)
}

/// Run a query, treating a missing table (an `OperationalError`) as no rows.
fn read_rows<T>(
    conn: &Connection,
    sql: &str,
    params: impl rusqlite::Params,
    map: impl FnMut(&rusqlite::Row<'_>) -> rusqlite::Result<T>,
) -> Result<Vec<T>> {
    let run = || -> rusqlite::Result<Vec<T>> {
        let mut stmt = conn.prepare(sql)?;
        let rows = stmt.query_map(params, map)?;
        rows.collect()
    };
    match run() {
        Ok(rows) => Ok(rows),
        Err(e) if is_operational(&e) => Ok(Vec::new()),
        Err(e) => Err(e.into()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wrap_then_unwrap_round_trips() {
        let p = Provenance {
            generator: "ds work-order verify",
            head_commit_sha: Some("abc"),
            created_at: "2026-12-27T10:00:00+00:00",
        };
        let text = wrap("hello \u{e9}\n", &p);
        let (content, env) = unwrap(Some(&text)).unwrap();
        assert_eq!(content.as_deref(), Some("hello \u{e9}\n"));
        let env = env.unwrap();
        assert_eq!(
            env.get("generator").unwrap().as_str(),
            Some("ds work-order verify")
        );
        assert!(env.get("content").is_none());
    }

    #[test]
    fn bare_text_has_no_envelope() {
        assert_eq!(unwrap(Some("plain")).unwrap(), (Some("plain".into()), None));
        assert_eq!(unwrap(Some("{not json")).unwrap().1, None);
        assert_eq!(unwrap(Some("{\"a\": 1}")).unwrap().1, None);
        assert_eq!(unwrap(None).unwrap(), (None, None));
    }

    fn artifact_db() -> Connection {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch(
            "CREATE TABLE business_work_order_artifacts (work_order_id TEXT, kind TEXT, \
             instance_key TEXT NOT NULL DEFAULT '', content TEXT, created_at TEXT, \
             updated_at TEXT, PRIMARY KEY (work_order_id, kind, instance_key));",
        )
        .unwrap();
        conn
    }

    fn planning_file(root: &Path, wo: &str, name: &str, bytes: &[u8]) {
        let dir = root.join("work-orders").join(wo);
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join(name), bytes).unwrap();
    }

    #[test]
    fn the_authority_wins_over_the_planning_copy() {
        let conn = artifact_db();
        let tmp = tempfile::tempdir().unwrap();
        planning_file(tmp.path(), "wo", "security-scan.md", b"from disk");
        set_wo_artifact(&conn, "wo", "security_scan", "from db", "", "t", None).unwrap();
        let got = artifact_with_envelope(&conn, "wo", "security_scan", Some(tmp.path())).unwrap();
        assert_eq!(got, (Some("from db".into()), None));
    }

    #[test]
    fn the_planning_copy_is_read_when_the_authority_has_none() {
        let conn = artifact_db();
        let tmp = tempfile::tempdir().unwrap();
        // Text mode: CRLF and a lone CR both read as LF.
        planning_file(tmp.path(), "wo", "security-scan.md", b"a\r\nb\rc\n");
        let got = artifact_with_envelope(&conn, "wo", "security_scan", Some(tmp.path())).unwrap();
        assert_eq!(got, (Some("a\nb\nc\n".into()), None));
        // An enveloped file is unwrapped.
        let p = Provenance {
            generator: "g",
            head_commit_sha: None,
            created_at: "t",
        };
        planning_file(
            tmp.path(),
            "wo",
            "review-verdict.json",
            wrap("{}", &p).as_bytes(),
        );
        let (content, env) =
            artifact_with_envelope(&conn, "wo", "review_verdict", Some(tmp.path())).unwrap();
        assert_eq!(content.as_deref(), Some("{}"));
        assert_eq!(env.unwrap().get("generator").unwrap().as_str(), Some("g"));
    }

    #[test]
    fn nothing_anywhere_is_none_and_no_root_never_reads_the_disk() {
        let conn = artifact_db();
        let tmp = tempfile::tempdir().unwrap();
        assert_eq!(
            artifact_with_envelope(&conn, "wo", "security_scan", Some(tmp.path())).unwrap(),
            (None, None)
        );
        planning_file(tmp.path(), "wo", "security-scan.md", b"x");
        assert_eq!(
            artifact_with_envelope(&conn, "wo", "security_scan", None).unwrap(),
            (None, None)
        );
    }

    #[test]
    fn a_kind_without_a_file_and_an_undecodable_file_are_refused() {
        let conn = artifact_db();
        let tmp = tempfile::tempdir().unwrap();
        assert!(artifact_with_envelope(&conn, "wo", "report", Some(tmp.path())).is_err());
        planning_file(tmp.path(), "wo", "api-contract.md", b"\xff\xfe");
        assert!(artifact_with_envelope(&conn, "wo", "api_contract", Some(tmp.path())).is_err());
    }
}
