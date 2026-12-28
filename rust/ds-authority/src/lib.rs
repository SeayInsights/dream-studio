//! `ds-authority`: the work-order slice of the Dream Studio authority, in Rust.
//!
//! The authority is event sourced: work-order state is a projection of
//! `business_canonical_events`. This crate ports the two pieces that decide what a work
//! order is: the lifecycle vocabulary and transition table (`lifecycle`) and the replay
//! that turns one canonical event into `business_work_orders` /
//! `work_order_dependencies` rows (`projection`). Parity with
//! `core.projections.work_order_projection.WorkOrderProjection` is proved by
//! `tests/parity.rs`.

pub mod artifacts;
pub mod client;
pub mod close_advisories;
pub mod close_exec;
pub mod close_gates;
pub mod close_review;
pub mod common;
pub mod design_brief;
pub mod error;
pub mod execution;
pub mod lifecycle;
pub mod milestone;
pub mod project;
pub mod projection;
pub mod pyjson;
pub mod pytext;
pub mod task;

pub use error::{AuthorityError, Result};
pub use projection::{apply_event, apply_event_at, replay};
