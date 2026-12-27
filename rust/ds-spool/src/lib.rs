//! `ds-spool`: the Dream Studio event spool in Rust.
//!
//! Emitters drop one JSON file per event into `<root>/spool/`; the ingestor claims each
//! file, writes it to the raw and dual-canonical tables and files it under `processed/` or
//! `failed/`. This crate ports the writer (`spool/writer.py`), the claim/ingest state
//! machine (`spool/ingestor.py`) and the stale-session cleanup. `tests/parity.rs` runs the
//! Python implementation and this one on the same spool and compares the files and the rows.

pub mod error;
pub mod ingest;
pub mod layout;
pub mod liveness;
pub mod writer;

pub use error::{Result, SpoolError};
pub use ingest::{ingest, ingest_pending, IngestResult};
pub use layout::{ensure_dirs, state_dir, SpoolState};
pub use writer::write_event;
