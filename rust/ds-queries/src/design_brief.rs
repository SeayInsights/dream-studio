//! `ds design-brief show PROJECT`: Python's `core/design_briefs/queries.py`
//! (`get_design_brief`) and the print in `interfaces/cli/commands/design_brief.py`.
//!
//! The one read here that prints text and not a document: with no brief on record the
//! command prints Python's `message` as a plain line, exit 0.

use rusqlite::Connection;

use crate::db;
use crate::pyout::{self, J};

/// The text a successful `design-brief show` prints (a document, or one plain line).
pub fn show(conn: &Connection, project_id: &str) -> Option<(String, u8)> {
    let row = db::first(
        conn,
        concat!(
            "SELECT brief_id, status, purpose, audience, tone, design_system,",
            " font_pairing, brand_tokens, raw_output, created_at, updated_at",
            " FROM business_design_briefs WHERE project_id = ? ORDER BY created_at DESC LIMIT 1"
        ),
        &[project_id],
    )?;
    let Some(row) = row else {
        let message = format!("No design brief. Create one: ds design-brief create {project_id}.");
        return Some((pyout::print(&message), 0));
    };
    let mut it = row.into_iter();
    let brief_id = it.next()?;
    // `result.get("brief_id") is None`: a stored NULL id reads as "no brief" and prints the
    // default text, since this branch of Python's result has no `message`.
    if brief_id == J::Null {
        return Some((pyout::print("No design brief found."), 0));
    }
    let status = it.next()?;
    let (purpose, audience, tone, design_system, font_pairing, brand_tokens) = (
        it.next()?,
        it.next()?,
        it.next()?,
        it.next()?,
        it.next()?,
        it.next()?,
    );
    let _raw_output = it.next()?;
    let (created_at, updated_at) = (it.next()?, it.next()?);
    let label = if status.as_str() == Some("locked") {
        "LOCKED"
    } else {
        "DRAFT \u{2014} not yet locked"
    };
    let doc = J::obj([
        ("ok", J::Bool(true)),
        ("brief_id", brief_id),
        ("project_id", J::s(project_id)),
        ("status", J::s(format!("Status: {label}"))),
        ("purpose", purpose),
        ("audience", audience),
        ("tone", tone),
        ("design_system", design_system),
        ("font_pairing", font_pairing),
        ("brand_tokens", brand_tokens),
        ("created_at", created_at),
        ("updated_at", updated_at),
    ]);
    Some((pyout::print_json(&doc), 0))
}
