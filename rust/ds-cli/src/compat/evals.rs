//! `ds eval baseline` with no flag: every stored baseline, `interfaces/cli/commands/eval.py`
//! over `core/eval/baseline.py::get_all_baselines`.
//!
//! The Python opens the authority with a plain `sqlite3.connect` (which creates an empty file
//! when there is none), runs `SELECT * FROM ds_eval_baselines ORDER BY eval_id, version` and
//! answers `[]` for any error at all (no table, not a database, undecodable text). This reads
//! the file read-only and does the same, and declines (Python answers) where Python would have
//! created the file or fails after the query: no authority file, or a BLOB value (`json.dumps`
//! raises `TypeError`).

use ds_authority::pyjson::PyJson;
use rusqlite::types::ValueRef;
use rusqlite::{Connection, OpenFlags};

use super::pyout::{dict, int, locate_db, print_json};
use super::{Env, Outcome};

pub fn baseline(home: Option<&str>, env: &Env) -> Option<Outcome> {
    let db = locate_db(home, env)?;
    if !db.is_file() {
        return None;
    }
    let rows = read_all(&db)?.unwrap_or_default();
    let count = rows.len() as i64;
    let doc = dict(vec![
        ("baselines", PyJson::List(rows)),
        ("count", int(count)),
    ]);
    Some(Outcome {
        stderr: String::new(),
        stdout: print_json(&doc),
        code: 0,
    })
}

/// `Some(Some(rows))`, `Some(None)` when Python's `except` answers `[]`, `None` to decline.
fn read_all(db: &std::path::Path) -> Option<Option<Vec<PyJson>>> {
    let Ok(conn) = Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY) else {
        return Some(None);
    };
    let Ok(mut stmt) = conn.prepare("SELECT * FROM ds_eval_baselines ORDER BY eval_id, version")
    else {
        return Some(None);
    };
    let names: Vec<String> = stmt.column_names().iter().map(|n| n.to_string()).collect();
    let Ok(mut rows) = stmt.query([]) else {
        return Some(None);
    };
    let mut out = Vec::new();
    loop {
        let row = match rows.next() {
            Ok(Some(row)) => row,
            Ok(None) => break,
            Err(_) => return Some(None),
        };
        let mut cells = Vec::new();
        for (i, name) in names.iter().enumerate() {
            let value = match row.get_ref(i) {
                Ok(v) => v,
                Err(_) => return Some(None),
            };
            let cell = match value {
                ValueRef::Null => PyJson::Null,
                ValueRef::Integer(n) => int(n),
                ValueRef::Real(f) => PyJson::Float(f),
                // Undecodable text is an OperationalError at fetch time: `[]`.
                ValueRef::Text(t) => match std::str::from_utf8(t) {
                    Ok(t) => PyJson::Str(t.to_string()),
                    Err(_) => return Some(None),
                },
                ValueRef::Blob(_) => return None,
            };
            cells.push((name.clone(), cell));
        }
        out.push(PyJson::Dict(cells));
    }
    Some(Some(out))
}
