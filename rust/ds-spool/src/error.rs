use thiserror::Error;

#[derive(Debug, Error)]
pub enum SpoolError {
    #[error("io: {0}")]
    Io(#[from] std::io::Error),
    #[error("json: {0}")]
    Json(#[from] serde_json::Error),
    /// Python's `ValueError` from `_validate_payload_keys`.
    #[error("Event '{event_type}' is missing required payload keys: {missing}")]
    MissingPayloadKeys { event_type: String, missing: String },
    #[error("the envelope has an {0} that has no Python-identical text form")]
    Unspellable(&'static str),
    #[error("{0}")]
    Events(#[from] ds_events::EventsError),
}

pub type Result<T> = std::result::Result<T, SpoolError>;
