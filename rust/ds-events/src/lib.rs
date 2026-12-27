//! Rust port of the Dream Studio event store's two ends: the dual-canonical writer
//! (`spool.ingestor._write_to_dual_canonical`) and the `canonical_events` reader
//! (`EventStore.query_events`).
//!
//! The Python is the specification. `tests/parity.rs` runs both implementations on the
//! same inputs and compares what lands in SQLite.

pub mod correlation;
pub mod error;
pub mod pyjson;
pub mod reader;
pub mod routes;
pub mod validator;
pub mod writer;

pub use error::{EventsError, Result};
pub use reader::{query_events, EventQuery};
pub use writer::{write_dual_canonical, write_dual_canonical_at, WriteOutcome};
