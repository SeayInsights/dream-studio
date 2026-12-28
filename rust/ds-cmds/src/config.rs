//! `ds config show` and `ds config set KEY VALUE`: `interfaces/cli/commands/config.py` over
//! `core/config/authority.py` (`list_config`, `set_config_value`).
//!
//! The rows live in `ds_config` of `<home>/state/studio.db`. Python opens that file with
//! `connect_existing` (`mode=rw`, never creating it); `show` swallows every failure and prints
//! an empty list, `set` lets one raise (a JSON error on stderr and exit 1). This port answers
//! `show` the same way and declines `set` whenever the write would not go through, so Python
//! can say why.

use ds_authority::pyjson::PyJson;
use rusqlite::params;

use crate::args::parse;
use crate::pyout::{dict, dumps, int, printed, string};
use crate::{locate, open_existing, Answer, Ctx};

/// `ds config show`.
pub fn show(home: Option<&str>, rest: &[String], ctx: &Ctx) -> Option<Answer> {
    parse(rest, &[], 0)?;
    let at = locate(home, ctx)?;
    let rows = list_config(&at.db)?;
    let count = rows.len() as i64;
    let doc = dict([
        ("ok", PyJson::Bool(true)),
        ("config", PyJson::List(rows)),
        ("count", int(count)),
    ]);
    Answer::out(printed(&dumps(&doc, Some(2), true)))
}

/// `list_config`: every row, or no rows when the database, the table or the read is not there.
/// `None` only for a stored value that is not text (Python would print it as it is).
fn list_config(db: &std::path::Path) -> Option<Vec<PyJson>> {
    let Some(conn) = open_existing(db) else {
        return Some(Vec::new());
    };
    let Ok(mut stmt) = conn.prepare("SELECT key, value, updated_at FROM ds_config ORDER BY key")
    else {
        return Some(Vec::new());
    };
    let Ok(mut rows) = stmt.query([]) else {
        return Some(Vec::new());
    };
    let mut out = Vec::new();
    loop {
        match rows.next() {
            Ok(Some(row)) => {
                let text = |i: usize| -> Option<PyJson> {
                    match row.get_ref(i).ok()? {
                        rusqlite::types::ValueRef::Null => Some(PyJson::Null),
                        rusqlite::types::ValueRef::Text(t) => {
                            Some(string(std::str::from_utf8(t).ok()?))
                        }
                        _ => None,
                    }
                };
                out.push(dict([
                    ("key", text(0)?),
                    ("value", text(1)?),
                    ("updated_at", text(2)?),
                ]));
            }
            Ok(None) => return Some(out),
            // Python's `fetchall()` raised inside `list_config`'s try: no rows at all.
            Err(_) => return Some(Vec::new()),
        }
    }
}

/// `ds config set KEY VALUE`.
pub fn set(home: Option<&str>, rest: &[String], ctx: &Ctx) -> Option<Answer> {
    let parsed = parse(rest, &[], 2)?;
    let (key, value) = (&parsed.positionals[0], &parsed.positionals[1]);
    let at = locate(home, ctx)?;
    let conn = open_existing(&at.db)?;
    conn.execute(
        "INSERT INTO ds_config (key, value, updated_at) VALUES (?, ?, datetime('now')) \
         ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')",
        params![key, value],
    )
    .ok()?;
    let doc = dict([
        ("ok", PyJson::Bool(true)),
        ("key", string(key)),
        ("value", string(value)),
    ]);
    Answer::out(printed(&dumps(&doc, Some(2), true)))
}
