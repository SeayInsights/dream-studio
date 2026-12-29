//! The shared test helper, included from `ds-golden` by path: `ds-native` is the one crate that
//! depends on no other workspace crate, tests included, so it takes the source rather than the
//! dependency (and keeps one definition of what a test may inherit).

#![allow(dead_code)]

#[path = "../../../ds-golden/src/hermetic.rs"]
pub mod hermetic;
