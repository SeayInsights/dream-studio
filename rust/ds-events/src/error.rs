use thiserror::Error;

#[derive(Debug, Error)]
pub enum EventsError {
    #[error("sqlite: {0}")]
    Sqlite(#[from] rusqlite::Error),
    #[error("io: {0}")]
    Io(#[from] std::io::Error),
    #[error("json: {0}")]
    Json(#[from] serde_json::Error),
    #[error("the event has no {0:?}")]
    MissingField(&'static str),
    #[error("cannot bind a {0} to a column, Python's sqlite3 refuses it too")]
    Unbindable(&'static str),
    #[error("an id of this type has no Python-identical text form: {0}")]
    UnsupportedId(String),
    #[error("trace filter key {0:?}: only letters, digits and underscore are allowed")]
    BadTraceKey(String),
    #[error("the validator cannot give Python's answer: {0}")]
    Unvalidatable(&'static str),
    #[error("{0}")]
    Store(#[from] ds_store::StoreError),
}

pub type Result<T> = std::result::Result<T, EventsError>;
