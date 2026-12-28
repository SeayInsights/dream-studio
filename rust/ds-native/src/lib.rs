//! Native pieces of the verified-run harness.
//!
//! [`contain::run`] executes a command under a wall-clock limit and an optional memory limit and
//! guarantees that nothing it started outlives it: on Windows the process is put in a Job Object
//! that kills the whole tree when the job closes, on Unix it leads its own session and the group
//! is killed.

pub mod ast;
pub mod contain;
pub mod context;
pub mod egress;
pub mod repo_map;
