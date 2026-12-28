//! `ds escalation list`, `status WORK_ORDER_ID` and `resolve WORK_ORDER_ID`:
//! `interfaces/cli/ds_escalation.py` over `core/work_orders/escalation.py`.
//!
//! An escalation is a `business_work_order_artifacts` row of kind `escalation` whose content
//! is a JSON object. Python reads each row tolerantly (a bad document becomes an `unknown`
//! escalation with empty fields) and prints strings, nulls and whatever else the object held.
//! This port renders the shapes the platform writes (text or null fields) and declines a row
//! whose fields hold anything else, so that Python prints it.
//!
//! `escalation` is an authority command: in a home that lost its authority Python refuses
//! with the way back, so this answers only over a database that has a schema, and only when
//! `DREAM_STUDIO_DB_PATH` does not name a different file than the one the artifact store
//! opens (`<home>/state/studio.db`).

use ds_authority::artifacts::{list_artifacts_by_kind, list_wo_artifacts, set_wo_artifact};
use ds_authority::pyjson::{loads, LoadError, PyJson};
use rusqlite::Connection;

use crate::args::{flag, parse, value};
use crate::pyout::{dict, dumps, printed, string};
use crate::{has_authority_schema, locate, open_existing, Answer, Ctx, Where};

const KIND: &str = "escalation";

/// One parsed escalation, as `_parse_escalation_artifact` builds it.
struct Record {
    work_order_id: String,
    kind: String,
    status: String,
    reason: PyJson,
    created_at: PyJson,
    resolved_at: PyJson,
    updated_at: String,
}

/// Everything a command needs from the home: where it is, and an open authority.
fn authority(home: Option<&str>, ctx: &Ctx) -> Option<(Where, Connection)> {
    let at = locate(home, ctx)?;
    if at.authority != at.db || !has_authority_schema(&at.authority) {
        return None;
    }
    let conn = open_existing(&at.db)?;
    Some((at, conn))
}

/// `data.get(key) or fallback` for a text field: a falsy value falls back, a truthy
/// non-text value is one this port does not render.
fn text_or(data: &PyJson, key: &str, fallback: &str) -> Option<String> {
    match data.get(key) {
        Some(v) if v.truthy() => v.as_str().map(str::to_string),
        _ => Some(fallback.to_string()),
    }
}

/// A field printed as it is: text, or null (an absent key reads as `default`).
fn plain(data: &PyJson, key: &str, default: PyJson) -> Option<PyJson> {
    match data.get(key) {
        None => Some(default),
        Some(PyJson::Null) => Some(PyJson::Null),
        Some(v @ PyJson::Str(_)) => Some(v.clone()),
        Some(_) => None,
    }
}

/// `json.loads(content) if content else {}`, with a document that is not an object as `{}`.
/// `Err(())`: a document this port cannot read the way Python does.
fn parse_content(content: &str) -> Result<PyJson, ()> {
    if content.is_empty() {
        return Ok(PyJson::Dict(Vec::new()));
    }
    match loads(content) {
        Ok(v @ PyJson::Dict(_)) => Ok(v),
        Ok(_) | Err(LoadError::Decode(_)) => Ok(PyJson::Dict(Vec::new())),
        Err(LoadError::Unsupported(_)) => Err(()),
    }
}

fn record(
    work_order_id: &str,
    instance_key: &str,
    content: &str,
    updated_at: &str,
) -> Option<Record> {
    let data = parse_content(content).ok()?;
    Some(Record {
        work_order_id: text_or(&data, "work_order_id", work_order_id)?,
        kind: text_or(&data, "type", instance_key)?,
        status: text_or(&data, "status", "unknown")?,
        reason: plain(&data, "reason", string(""))?,
        created_at: plain(&data, "created_at", string(""))?,
        resolved_at: plain(&data, "resolved_at", PyJson::Null)?,
        updated_at: updated_at.to_string(),
    })
}

impl Record {
    fn to_json(&self) -> PyJson {
        dict([
            ("work_order_id", string(&self.work_order_id)),
            ("type", string(&self.kind)),
            ("status", string(&self.status)),
            ("reason", self.reason.clone()),
            ("created_at", self.created_at.clone()),
            ("resolved_at", self.resolved_at.clone()),
            ("updated_at", string(&self.updated_at)),
        ])
    }

    /// `str(rec.get(key, "") or "")` for a field that is text or null.
    fn text_of(value: &PyJson) -> String {
        value.as_str().unwrap_or("").to_string()
    }
}

/// `f"{text:<{width}}"`: padded with spaces to `width` code points.
fn pad(text: &str, width: usize) -> String {
    let n = text.chars().count();
    format!("{text}{}", " ".repeat(width.saturating_sub(n)))
}

pub fn list(home: Option<&str>, rest: &[String], ctx: &Ctx) -> Option<Answer> {
    let parsed = parse(rest, &[flag("--all"), flag("--json")], 0)?;
    let (_, conn) = authority(home, ctx)?;
    let include_resolved = parsed.flag("--all");
    let mut rows = Vec::new();
    for (wo, key, content, updated) in list_artifacts_by_kind(&conn, KIND).ok()? {
        let rec = record(&wo, &key, &content, &updated)?;
        if !include_resolved && rec.status != "unresolved" {
            continue;
        }
        rows.push(rec);
    }
    if parsed.flag("--json") {
        let doc = dict([
            ("ok", PyJson::Bool(true)),
            (
                "escalations",
                PyJson::List(rows.iter().map(Record::to_json).collect()),
            ),
        ]);
        return Answer::out(printed(&dumps(&doc, None, false)));
    }
    if rows.is_empty() {
        let scope = if include_resolved {
            "escalations"
        } else {
            "open escalations"
        };
        return Answer::out(printed(&format!("No {scope}.")));
    }
    let header = format!(
        "{}  {}  {}  {}",
        pad("WORK_ORDER", 10),
        pad("TYPE", 10),
        pad("STATUS", 12),
        pad("REASON", 40)
    );
    let mut out = String::new();
    out.push_str(&header);
    out.push('\n');
    out.push_str(&"-".repeat(header.chars().count()));
    out.push('\n');
    for rec in &rows {
        let wo_short: String = rec.work_order_id.chars().take(8).collect();
        let mut reason = Record::text_of(&rec.reason);
        if reason.chars().count() > 40 {
            reason = reason.chars().take(39).collect::<String>() + "\u{2026}";
        }
        out.push_str(&format!(
            "{}  {}  {}  {}\n",
            pad(&wo_short, 10),
            pad(&rec.kind, 10),
            pad(&rec.status, 12),
            pad(&reason, 40)
        ));
    }
    out.push_str(&format!("\n{} escalation(s).\n", rows.len()));
    Answer::out(crate::pyout::text(&out))
}

pub fn status(home: Option<&str>, rest: &[String], ctx: &Ctx) -> Option<Answer> {
    let parsed = parse(rest, &[flag("--json")], 1)?;
    let wo = &parsed.positionals[0];
    let (_, conn) = authority(home, ctx)?;
    let mut rows = Vec::new();
    for (key, content) in list_wo_artifacts(&conn, wo, KIND).ok()? {
        rows.push(record(wo, &key, &content, "")?);
    }
    if parsed.flag("--json") {
        let doc = dict([
            ("ok", PyJson::Bool(true)),
            ("work_order_id", string(wo)),
            (
                "escalations",
                PyJson::List(rows.iter().map(Record::to_json).collect()),
            ),
        ]);
        return Answer::out(printed(&dumps(&doc, None, false)));
    }
    if rows.is_empty() {
        return Answer::out(printed(&format!("No escalations for work order {wo}.")));
    }
    let mut out = format!("Escalations for work order {wo}:\n");
    for rec in &rows {
        let mut line = format!("  [{}] {}", rec.status, rec.kind);
        let reason = Record::text_of(&rec.reason);
        if !reason.is_empty() {
            line.push_str(&format!(" \u{2014} {reason}"));
        }
        out.push_str(&line);
        out.push('\n');
        let created = Record::text_of(&rec.created_at);
        if !created.is_empty() {
            out.push_str(&format!("      created:  {created}\n"));
        }
        let resolved = Record::text_of(&rec.resolved_at);
        if !resolved.is_empty() {
            out.push_str(&format!("      resolved: {resolved}\n"));
        }
    }
    Answer::out(crate::pyout::text(&out))
}

pub fn resolve(home: Option<&str>, rest: &[String], ctx: &Ctx) -> Option<Answer> {
    let parsed = parse(rest, &[value("--type"), value("--note"), flag("--json")], 1)?;
    let wo = &parsed.positionals[0];
    let kind = match parsed.value("--type") {
        Some(t @ ("retrycap" | "outcome")) => Some(t),
        Some(_) => return None, // argparse: invalid choice
        None => None,
    };
    let note = parsed.value("--note").unwrap_or("");
    let (_, conn) = authority(home, ctx)?;

    let mut rows = list_wo_artifacts(&conn, wo, KIND).ok()?;
    if let Some(k) = kind {
        rows.retain(|(ik, _)| ik == k);
    }
    // Decide everything that could make this port decline before the first write.
    let mut plan: Vec<(String, PyJson, bool, String)> = Vec::new(); // (instance key, data, was resolved, type)
    for (ik, content) in &rows {
        let data = parse_content(content).ok()?;
        let kind_text = text_or(&data, "type", ik)?;
        let was_resolved = data.get("status") == Some(&string("resolved"));
        plan.push((ik.clone(), data, was_resolved, kind_text));
    }
    let now = ctx.isoformat();
    let mut resolved: Vec<String> = Vec::new();
    let mut already: Vec<String> = Vec::new();
    for (ik, mut data, was_resolved, kind_text) in plan {
        if was_resolved {
            already.push(kind_text);
            continue;
        }
        set_key(&mut data, "status", string("resolved"));
        set_key(&mut data, "resolved_at", string(&now));
        if !note.is_empty() {
            set_key(&mut data, "resolution_note", string(note));
        }
        let content = dumps(&data, None, false);
        if let Err(e) = set_wo_artifact(&conn, wo, KIND, &content, &ik, &ctx.isoformat(), None) {
            return Some(sqlite_failure(&e.to_string()));
        }
        resolved.push(kind_text);
    }
    let found = !rows.is_empty();
    let code = u8::from(!found);
    let names = |v: &[String]| PyJson::List(v.iter().map(|s| string(s)).collect());
    if parsed.flag("--json") {
        let doc = dict([
            ("ok", PyJson::Bool(found)),
            ("work_order_id", string(wo)),
            ("resolved", names(&resolved)),
            ("already_resolved", names(&already)),
            ("found", PyJson::Bool(found)),
        ]);
        return Answer::with_code(printed(&dumps(&doc, None, false)), code);
    }
    if !found {
        let target = kind.map(|t| format!(" ({t})")).unwrap_or_default();
        return Answer::with_code(
            printed(&format!("No escalation{target} found for work order {wo}.")),
            code,
        );
    }
    let mut out = String::new();
    if !resolved.is_empty() {
        out.push_str(&format!(
            "Resolved {} escalation(s) for work order {wo}.\n",
            resolved.join(", ")
        ));
    }
    if !already.is_empty() {
        out.push_str(&format!("Already resolved: {}.\n", already.join(", ")));
    }
    Answer::with_code(crate::pyout::text(&out), code)
}

/// `data[key] = value`: replaces in place, or appends.
fn set_key(data: &mut PyJson, key: &str, value: PyJson) {
    if let PyJson::Dict(items) = data {
        match items.iter_mut().find(|(k, _)| k == key) {
            Some(slot) => slot.1 = value,
            None => items.push((key.to_string(), value)),
        }
    }
}

/// What `ds` prints when a `sqlite3.Error` escapes a command: the error as JSON on stderr, exit 1.
fn sqlite_failure(message: &str) -> Answer {
    let doc = dict([("ok", PyJson::Bool(false)), ("error", string(message))]);
    Answer {
        stdout: String::new(),
        stderr: crate::pyout::printed(&dumps(&doc, Some(2), false)),
        code: 1,
    }
}
