//! The projection engine: reads the dual canonical tables and dispatches events to projections.
//!
//! Port of `core/projections/framework*.py`: cursor-based incremental dispatch
//! (`ProjectionEngine.run_cycle`), the retry queue and dead letter, and the full rebuild. The six
//! projections `ds-authority` implements are the registry; there is no plug-in surface.
//!
//! Not ported: the DuckDB mirror (`dispatch_to_duckdb`), the legacy `canonical_events` path
//! (`apply_incremental`, `consumers.py` is an empty stub), the event-type registry warning at
//! registration, and logging.

mod engine;
mod event;
mod registry;
mod time;

pub use engine::{Engine, ProjectionResult};
pub use registry::{builtin, Projection, RetryPolicy, Source};
pub use time::Instant;

#[derive(Debug, thiserror::Error)]
pub enum EngineError {
    #[error("sqlite: {0}")]
    Sqlite(#[from] rusqlite::Error),
    #[error("Projection '{0}' is not registered")]
    NotRegistered(String),
}

pub type Result<T> = std::result::Result<T, EngineError>;
