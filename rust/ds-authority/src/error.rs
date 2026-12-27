use thiserror::Error;

#[derive(Debug, Error)]
pub enum AuthorityError {
    #[error("sqlite: {0}")]
    Sqlite(#[from] rusqlite::Error),
    #[error("event field `{0}` is missing")]
    MissingField(&'static str),
    #[error("event field `{field}` has a value this port does not bind: {why}")]
    Unbindable { field: String, why: &'static str },
}

pub type Result<T> = std::result::Result<T, AuthorityError>;
