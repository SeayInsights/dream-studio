//! `ds work-order affirm-impact` (`interfaces/cli/commands/work_order_query.py`:
//! `_work_order_affirm_impact`, over `core/gates/change_impact.py`).
//!
//! Records an `impact_affirmation` artifact: a checkbox per impact class and an optional note.
//! Python writes it through `connect_existing`, a plain read-write open of a file that must
//! exist: no migration, no WAL pragma, no foreign-key pragma, a two-second lock wait. A work
//! order that does not exist is not checked for.

use std::time::Duration;

use ds_authority::artifacts;
use ds_authority::pytext;
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Value};

use crate::{DoorError, Env, Result};

/// `IMPACT_CLASSES`, in the order the artifact lists them.
pub const IMPACT_CLASSES: [&str; 4] = ["auth", "contract", "migration", "changelog"];

/// `render_affirmation`.
pub fn render_affirmation(touched: &[&str], note: &str) -> String {
    let mut lines = vec!["# Change-Impact Affirmation".to_string(), String::new()];
    for class in IMPACT_CLASSES {
        let mark = if touched.iter().any(|t| t.to_lowercase() == class) {
            "x"
        } else {
            " "
        };
        lines.push(format!("- [{mark}] {class}"));
    }
    let note = pytext::strip(note);
    if !note.is_empty() {
        lines.push(String::new());
        lines.push(format!("Note: {note}"));
    }
    lines.join("\n") + "\n"
}

/// `connect_existing(path, timeout=2.0)`: read-write, never creates the file.
fn connect_existing(env: &Env) -> Result<Connection> {
    let conn = Connection::open_with_flags(
        &env.db,
        OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_URI,
    )?;
    conn.busy_timeout(Duration::from_secs(2))?;
    Ok(conn)
}

/// `_work_order_affirm_impact`: the document it prints (`ok` false when the artifact table is
/// absent or refuses the row).
pub fn affirm_impact(
    env: &Env,
    work_order_id: &str,
    touched: &[&str],
    note: &str,
) -> Result<Value> {
    let conn = connect_existing(env)?;
    let now = env.now();
    let stored = artifacts::set_wo_artifact(
        &conn,
        work_order_id,
        "impact_affirmation",
        &render_affirmation(touched, note),
        "",
        &now,
        None,
    )
    .map_err(|e| match e {
        ds_authority::AuthorityError::Sqlite(e) => DoorError::Sqlite(e),
        other => DoorError::Authority(other),
    })?;
    let mut doc = json!({
        "ok": stored,
        "work_order_id": work_order_id,
        "touched": touched,
        "note": note,
    });
    if !stored {
        doc["error"] = json!("impact affirmation not stored (artifact table absent?)");
    }
    Ok(doc)
}
