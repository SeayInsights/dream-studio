use thiserror::Error;

#[derive(Debug, Error)]
pub enum AuthorityError {
    #[error("sqlite: {0}")]
    Sqlite(#[from] rusqlite::Error),
    #[error("event field `{0}` is missing")]
    MissingField(&'static str),
    #[error("event field `{field}` has a value this port does not bind: {why}")]
    Unbindable { field: String, why: &'static str },
    /// A stored value the Python code would also trip over (it raises `AttributeError` or
    /// `TypeError` on it), or one this port cannot represent. Named so a caller can tell it
    /// from a database failure.
    #[error("{0}")]
    Unsupported(String),
}

pub type Result<T> = std::result::Result<T, AuthorityError>;

/// The SQLite result code and message inside a `rusqlite` error, when it carries one.
fn failure(err: &rusqlite::Error) -> Option<(rusqlite::ffi::Error, Option<String>)> {
    match err {
        rusqlite::Error::SqliteFailure(e, msg) => Some((*e, msg.clone())),
        rusqlite::Error::SqlInputError { error, msg, .. } => Some((*error, Some(msg.clone()))),
        _ => None,
    }
}

/// The name of the Python `sqlite3` exception class a `rusqlite` error corresponds to.
///
/// Python's module maps the SQLite result code to a class (`SQLITE_ERROR`, `BUSY`,
/// `CANTOPEN`... are `OperationalError`; `CONSTRAINT` is `IntegrityError`; `CORRUPT` and the
/// unlisted codes are `DatabaseError`). Two gates branch on the class and one prints it.
pub fn py_exception_class(err: &rusqlite::Error) -> &'static str {
    use rusqlite::ffi::ErrorCode as C;
    let Some((e, _)) = failure(err) else {
        return "DatabaseError";
    };
    match e.code {
        C::ConstraintViolation | C::TypeMismatch => "IntegrityError",
        C::TooBig => "DataError",
        C::DatabaseCorrupt | C::NotADatabase => "DatabaseError",
        C::ApiMisuse | C::ParameterOutOfRange => "InterfaceError",
        C::InternalMalfunction | C::NotFound => "InternalError",
        C::OutOfMemory => "MemoryError",
        _ => "OperationalError",
    }
}

/// Is the error a Python `sqlite3.OperationalError`?
pub fn is_operational(err: &rusqlite::Error) -> bool {
    py_exception_class(err) == "OperationalError"
}

/// `str(exc)` of the Python exception for a `rusqlite` error.
pub fn py_message(err: &rusqlite::Error) -> String {
    match failure(err) {
        Some((e, msg)) => {
            msg.unwrap_or_else(|| rusqlite::ffi::code_to_str(e.extended_code).to_string())
        }
        None => err.to_string(),
    }
}
