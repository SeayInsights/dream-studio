//! Reading rows the way Python's `sqlite3` module hands them over.
//!
//! A column holds whatever storage class SQLite stored, whatever its declared type says, so a
//! row is a list of [`J`] values: NULL, an integer, a real, or text. A BLOB (Python: `bytes`,
//! which `json.dumps` cannot write), text that is not UTF-8 (Python: an `OperationalError`)
//! and any SQL error all make a query return `None`: the one answer this crate gives for
//! "what Python does here is not what I would do", which routes the command to Python.

use rusqlite::types::ValueRef;
use rusqlite::{Connection, ToSql};

use crate::pyout::J;

fn cell(v: ValueRef<'_>) -> Option<J> {
    Some(match v {
        ValueRef::Null => J::Null,
        ValueRef::Integer(i) => J::Int(i),
        ValueRef::Real(f) => J::Real(f),
        ValueRef::Text(bytes) => J::Str(std::str::from_utf8(bytes).ok()?.to_string()),
        ValueRef::Blob(_) => return None,
    })
}

/// `conn.execute(sql, params).fetchall()`, every parameter bound as text.
pub fn rows(conn: &Connection, sql: &str, params: &[&str]) -> Option<Vec<Vec<J>>> {
    let mut stmt = conn.prepare(sql).ok()?;
    let width = stmt.column_count();
    let bound: Vec<&dyn ToSql> = params.iter().map(|p| p as &dyn ToSql).collect();
    let mut cursor = stmt.query(bound.as_slice()).ok()?;
    let mut out = Vec::new();
    while let Some(row) = cursor.next().ok()? {
        let mut values = Vec::with_capacity(width);
        for i in 0..width {
            values.push(cell(row.get_ref(i).ok()?)?);
        }
        out.push(values);
    }
    Some(out)
}

/// `.fetchone()`: the first row, if any.
pub fn first(conn: &Connection, sql: &str, params: &[&str]) -> Option<Option<Vec<J>>> {
    Some(rows(conn, sql, params)?.into_iter().next())
}

/// `SELECT COUNT(*) ...`.
pub fn count(conn: &Connection, sql: &str, params: &[&str]) -> Option<i64> {
    match first(conn, sql, params)??.first()? {
        J::Int(n) => Some(*n),
        _ => None,
    }
}

/// Text of a value that Python goes on to treat as a `str` (slice, `len`, `in`, f-string):
/// anything else (a number stored in a text column, say) would behave differently there, so
/// it is not answered.
pub fn text(v: &J) -> Option<&str> {
    v.as_str()
}
