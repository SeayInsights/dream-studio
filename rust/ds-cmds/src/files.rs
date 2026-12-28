//! `ds files list`, `read`, `write --content` and `add`: `interfaces/cli/ds_files.py` over
//! `core/files/store.py`, the versioned artifact docstore in `<home>/state/files.db`.
//!
//! files.db is its own SQLite file, created on first use (Python opens it with `sqlite3.connect`,
//! sets WAL and runs the schema script, even for a read). This port does the same, and
//! declines a files.db whose table predates the current category CHECK or the work-order
//! column (Python rebuilds the table; not carried) before it has touched it.
//!
//! Declined, because Python's answer depends on something this port cannot see:
//!
//! * `files write` without `--content`: it reads standard input in the platform's text
//!   encoding with universal newlines, and a declined line cannot give Python the input back;
//! * a name with an extension and no `--content-type` (`write`, and `add` for the file name):
//!   `mimetypes.guess_type` reads the machine's registry or `mime.types`.

use ds_authority::pyjson::PyJson;
use ds_authority::pytext::repr_str;
use rusqlite::{params, Connection, OpenFlags, OptionalExtension};
use sha2::{Digest, Sha256};

use crate::args::{flag, parse, small_int, value};
use crate::pyout::{dict, dumps, int, printed, string, text};
use crate::{absolute, lifecycle::resolve_lenient, locate, Answer, Ctx, Where};

const CATEGORIES: &[&str] = &[
    "handoff", "evidence", "release", "rollback", "export", "planning",
];

/// `_DDL`, statement for statement.
const DDL: &str = "
CREATE TABLE IF NOT EXISTS ds_files (
    file_id      TEXT    NOT NULL PRIMARY KEY,
    project_id   TEXT,
    work_order_id TEXT,
    category     TEXT    NOT NULL
                         CHECK (category IN ('handoff','evidence','release','rollback','export','planning')),
    name         TEXT    NOT NULL,
    version      INTEGER NOT NULL DEFAULT 1,
    content_type TEXT    NOT NULL,
    content      BLOB    NOT NULL,
    correlation_id TEXT,
    created_at   TEXT    NOT NULL
                         DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    created_by   TEXT,
    expires_at   TEXT,
    checksum     TEXT
);
CREATE INDEX IF NOT EXISTS idx_ds_files_project_category
    ON ds_files (project_id, category);
CREATE INDEX IF NOT EXISTS idx_ds_files_name_version
    ON ds_files (name, version);
CREATE INDEX IF NOT EXISTS idx_ds_files_work_order ON ds_files (work_order_id);
";

/// Open files.db as `connect_files` + `ensure_files_schema` do. `None` (nothing touched) when
/// the file holds a table Python would rebuild or alter.
fn open_files(at: &Where) -> Option<Connection> {
    let dir = at.home.join("state");
    let path = dir.join("files.db");
    if path.exists() {
        let ro = Connection::open_with_flags(&path, OpenFlags::SQLITE_OPEN_READ_ONLY).ok()?;
        let sql: Option<String> = ro
            .query_row(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='ds_files'",
                [],
                |r| r.get(0),
            )
            .optional()
            .ok()?;
        if let Some(sql) = sql {
            if !CATEGORIES.iter().all(|c| sql.contains(&format!("'{c}'"))) {
                return None;
            }
            let has_column: bool = ro
                .query_row(
                    "SELECT 1 FROM pragma_table_info('ds_files') WHERE name = 'work_order_id'",
                    [],
                    |_| Ok(true),
                )
                .optional()
                .ok()?
                .unwrap_or(false);
            if !has_column {
                return None;
            }
        }
    }
    std::fs::create_dir_all(&dir).ok()?;
    let conn = Connection::open(&path).ok()?;
    conn.busy_timeout(std::time::Duration::from_secs(5)).ok()?;
    conn.query_row("PRAGMA journal_mode=WAL", [], |_| Ok(()))
        .ok()?;
    conn.execute_batch("PRAGMA foreign_keys=ON").ok()?;
    conn.execute_batch(DDL).ok()?;
    Some(conn)
}

/// `mimetypes.guess_type(name)[0] or "text/markdown"`, for the one case that does not read
/// the machine: a name with no extension (and nothing that reads as a URL scheme).
fn default_content_type(name: &str, given: Option<&str>) -> Option<String> {
    if let Some(t) = given.filter(|t| !t.is_empty()) {
        return Some(t.to_string());
    }
    (!name.contains('.') && !name.contains(':')).then(|| "text/markdown".to_string())
}

fn category(parsed: &crate::args::Parsed, default: Option<&str>) -> Option<Option<String>> {
    match parsed.value("--category") {
        Some(c) if CATEGORIES.contains(&c) => Some(Some(c.to_string())),
        Some(_) => None, // argparse: invalid choice
        None => Some(default.map(str::to_string)),
    }
}

pub fn list(home: Option<&str>, rest: &[String], ctx: &Ctx) -> Option<Answer> {
    let parsed = parse(
        rest,
        &[
            value("--project-id"),
            value("--category"),
            value("--work-order"),
        ],
        0,
    )?;
    let cat = category(&parsed, None)?;
    let at = locate(home, ctx)?;
    let conn = open_files(&at)?;
    let mut clauses = Vec::new();
    let mut args: Vec<String> = Vec::new();
    for (column, v) in [
        (
            "project_id",
            parsed.value("--project-id").map(str::to_string),
        ),
        ("category", cat),
        (
            "work_order_id",
            parsed.value("--work-order").map(str::to_string),
        ),
    ] {
        if let Some(v) = v {
            clauses.push(format!("{column} = ?"));
            args.push(v);
        }
    }
    let where_sql = if clauses.is_empty() {
        String::new()
    } else {
        format!("WHERE {}", clauses.join(" AND "))
    };
    let mut stmt = conn
        .prepare(&format!(
            "SELECT file_id, name, version, category, created_at FROM ds_files {where_sql} \
             ORDER BY created_at DESC"
        ))
        .ok()?;
    let rows: Vec<(String, String, i64, String, String)> = stmt
        .query_map(rusqlite::params_from_iter(args.iter()), |r| {
            Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?))
        })
        .ok()?
        .collect::<Result<_, _>>()
        .ok()?;
    if rows.is_empty() {
        return Answer::out(printed("No files found."));
    }
    let pad = |s: &str, w: usize| format!("{s}{}", " ".repeat(w.saturating_sub(s.chars().count())));
    let lpad =
        |s: &str, w: usize| format!("{}{s}", " ".repeat(w.saturating_sub(s.chars().count())));
    let header = format!(
        "{}  {}  {}  {}  {}",
        pad("ID", 8),
        pad("NAME", 30),
        lpad("VER", 7),
        pad("CATEGORY", 10),
        pad("CREATED_AT", 24)
    );
    let mut out = format!("{header}\n{}\n", "-".repeat(header.chars().count()));
    for (id, name, version, category, created) in &rows {
        let short: String = id.chars().take(8).collect();
        let name = if name.chars().count() > 30 {
            name.chars().take(29).collect::<String>() + "\u{2026}"
        } else {
            name.clone()
        };
        out.push_str(&format!(
            "{}  {}  {}  {}  {}\n",
            pad(&short, 8),
            pad(&name, 30),
            lpad(&version.to_string(), 7),
            pad(category, 10),
            pad(created, 24)
        ));
    }
    out.push_str(&format!("\n{} file(s).\n", rows.len()));
    Answer::out(text(&out))
}

pub fn read(home: Option<&str>, rest: &[String], ctx: &Ctx) -> Option<Answer> {
    let parsed = parse(rest, &[value("--project-id"), value("--version")], 1)?;
    let name = &parsed.positionals[0];
    let version = match parsed.value("--version") {
        Some(v) => Some(i64::try_from(small_int(v)?).ok()?),
        None => None,
    };
    let project = parsed.value("--project-id");
    let at = locate(home, ctx)?;
    let conn = open_files(&at)?;
    let row: Option<Vec<u8>> = match version {
        Some(v) => conn.query_row(
            "SELECT content FROM ds_files WHERE name = ? AND project_id IS ? AND version = ?",
            params![name, project, v],
            |r| content_bytes(r, 0),
        ),
        None => conn.query_row(
            "SELECT content FROM ds_files WHERE name = ? AND project_id IS ? \
             ORDER BY version DESC LIMIT 1",
            params![name, project],
            |r| content_bytes(r, 0),
        ),
    }
    .optional()
    .ok()?;
    let Some(raw) = row else {
        let project_repr = project.map(repr_str).unwrap_or_else(|| "None".into());
        let message = format!(
            "No file found with name={} (project_id={})",
            repr_str(name),
            project_repr
        );
        // `str(KeyError(message))` is the repr of the message.
        let doc = dict([
            ("ok", PyJson::Bool(false)),
            ("error", string(&repr_str(&message))),
        ]);
        return Some(Answer {
            stdout: String::new(),
            stderr: printed(&dumps(&doc, None, false)),
            code: 1,
        });
    };
    // Non-UTF-8 content is written as raw bytes by Python; a text answer is all this carries.
    let decoded = String::from_utf8(raw).ok()?;
    Answer::out(text(&decoded))
}

fn content_bytes(r: &rusqlite::Row<'_>, i: usize) -> rusqlite::Result<Vec<u8>> {
    match r.get_ref(i)? {
        rusqlite::types::ValueRef::Blob(b) => Ok(b.to_vec()),
        rusqlite::types::ValueRef::Text(t) => Ok(t.to_vec()),
        _ => Err(rusqlite::Error::InvalidColumnType(
            i,
            "content".into(),
            rusqlite::types::Type::Null,
        )),
    }
}

/// `write_file`, then Python's read-back (`read_file`). `Err(message)` is what the command
/// prints as `{"ok": false, "error": message}`.
struct Stored<'a> {
    name: &'a str,
    content: &'a [u8],
    content_type: &'a str,
    category: &'a str,
    project_id: Option<&'a str>,
    work_order_id: Option<&'a str>,
}

fn write_file(conn: &Connection, ctx: &Ctx, s: &Stored) -> Option<Result<String, String>> {
    let file_id = (ctx.new_id)();
    let correlation_id = (ctx.new_id)();
    let now = (ctx.now)();
    let iso = now.isoformat();
    let created_at = format!("{}.{:06}Z", &iso[..19], now.micros);
    let checksum = format!("{:x}", Sha256::digest(s.content));
    let version: i64 = conn
        .query_row(
            "SELECT MAX(version) FROM ds_files WHERE name = ? AND project_id IS ?",
            params![s.name, s.project_id],
            |r| r.get::<_, Option<i64>>(0),
        )
        .ok()?
        .map_or(1, |v| v + 1);
    conn.execute(
        "INSERT INTO ds_files (file_id, project_id, work_order_id, category, name, version, \
         content_type, content, correlation_id, created_at, created_by, expires_at, checksum) \
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        params![
            file_id,
            s.project_id,
            s.work_order_id,
            s.category,
            s.name,
            version,
            s.content_type,
            s.content,
            correlation_id,
            created_at,
            "cli",
            Option::<String>::None,
            checksum
        ],
    )
    .ok()?;
    let (stored, stored_sum): (Vec<u8>, Option<String>) = conn
        .query_row(
            "SELECT content, checksum FROM ds_files WHERE file_id = ?",
            params![file_id],
            |r| Ok((content_bytes(r, 0)?, r.get(1)?)),
        )
        .ok()?;
    if stored != s.content || stored_sum.as_deref() != Some(checksum.as_str()) {
        return Some(Err(format!(
            "stored content does not match what was supplied (supplied {} bytes, stored {} bytes)",
            s.content.len(),
            stored.len()
        )));
    }
    Some(Ok(file_id))
}

fn failure(message: &str) -> Option<Answer> {
    let doc = dict([("ok", PyJson::Bool(false)), ("error", string(message))]);
    Answer::with_code(printed(&dumps(&doc, None, false)), 1)
}

fn stored_doc(
    file_id: &str,
    name: &str,
    category: &str,
    content_type: &str,
    bytes: usize,
) -> String {
    let doc = dict([
        ("ok", PyJson::Bool(true)),
        ("file_id", string(file_id)),
        ("name", string(name)),
        ("category", string(category)),
        ("content_type", string(content_type)),
        ("bytes", int(bytes as i64)),
    ]);
    printed(&dumps(&doc, None, false))
}

pub fn write(home: Option<&str>, rest: &[String], ctx: &Ctx) -> Option<Answer> {
    let parsed = parse(
        rest,
        &[
            value("--content"),
            flag("--allow-empty"),
            value("--category"),
            value("--project-id"),
            value("--content-type"),
            value("--work-order"),
        ],
        1,
    )?;
    let name = &parsed.positionals[0];
    let content = parsed.value("--content")?; // no --content: standard input is Python's
    let cat = category(&parsed, Some("planning"))?.expect("a default was given");
    if content.is_empty() && !parsed.flag("--allow-empty") {
        return failure(
            "refusing to store empty content (from --content); nothing was written. \
             Pass --allow-empty if an empty artifact is intended.",
        );
    }
    let content_type = default_content_type(name, parsed.value("--content-type"))?;
    let at = locate(home, ctx)?;
    let conn = open_files(&at)?;
    let stored = Stored {
        name,
        content: content.as_bytes(),
        content_type: &content_type,
        category: &cat,
        project_id: parsed.value("--project-id"),
        work_order_id: parsed.value("--work-order"),
    };
    match write_file(&conn, ctx, &stored)? {
        Ok(id) => Answer::out(stored_doc(&id, name, &cat, &content_type, content.len())),
        Err(message) => failure(&message),
    }
}

/// `_default_artifact_name`: the cwd-relative POSIX path of the file, else its own name.
fn default_artifact_name(path: &std::path::Path, ctx: &Ctx) -> String {
    let resolved = resolve_lenient(path, &ctx.cwd);
    let cwd = resolve_lenient(&ctx.cwd, &ctx.cwd);
    match resolved.strip_prefix(&cwd) {
        Ok(rel) if !rel.as_os_str().is_empty() => rel
            .components()
            .map(|c| c.as_os_str().to_string_lossy().into_owned())
            .collect::<Vec<_>>()
            .join("/"),
        _ => path
            .file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .unwrap_or_default(),
    }
}

pub fn add(home: Option<&str>, rest: &[String], ctx: &Ctx) -> Option<Answer> {
    let parsed = parse(
        rest,
        &[
            value("--project-id"),
            value("--category"),
            value("--name"),
            value("--content-type"),
            value("--work-order"),
        ],
        1,
    )?;
    let path = absolute(&parsed.positionals[0], &ctx.cwd);
    let cat = category(&parsed, Some("evidence"))?.expect("a default was given");
    if !path.is_file() {
        return failure(&format!("not a file: {}", parsed.positionals[0]));
    }
    let name = match parsed.value("--name").filter(|n| !n.is_empty()) {
        Some(n) => n.to_string(),
        None => default_artifact_name(&path, ctx),
    };
    let file_name = path.file_name()?.to_string_lossy().into_owned();
    let content_type = default_content_type(&file_name, parsed.value("--content-type"))?;
    let content = std::fs::read(&path).ok()?;
    let at = locate(home, ctx)?;
    let conn = open_files(&at)?;
    let stored = Stored {
        name: &name,
        content: &content,
        content_type: &content_type,
        category: &cat,
        project_id: parsed.value("--project-id"),
        work_order_id: parsed.value("--work-order"),
    };
    match write_file(&conn, ctx, &stored)? {
        Ok(id) => Answer::out(stored_doc(&id, &name, &cat, &content_type, content.len())),
        Err(message) => failure(&message),
    }
}
