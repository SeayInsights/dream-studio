//! Function-level analysis of source files with tree-sitter: which functions a file defines,
//! a fingerprint of each that ignores what does not change behaviour, a structural similarity
//! between two functions, and what changed between two versions of a file.
//!
//! This is the multi-language form of `core/verified_runs/pyfunctions.py` (Python, by the `ast`
//! module) for Python, JavaScript, TypeScript and Rust. The unit, the qualified names, the `#n`
//! suffix for a name defined again in one scope, the three hashes (`full`, `body`, `fingerprint`),
//! the grams and the diff follow it. The trees are tree-sitter's, not Python's `ast`, so a hash is
//! not equal to the Python one; what `tests/ast_parity.rs` compares is what the hashes are for:
//! the functions found, and which of them are the same function.
//!
//! A function defined inside another function is part of the outer one. A file with a syntax
//! error is refused ([`AstError::Syntax`]) rather than analysed partly.

mod bind;
mod calls;
mod diff;
mod extract;
mod lang;
mod tree;

pub use diff::{diff_functions, ChangeSet, Changed, Rename};
pub use extract::{extract_functions, similarity, Function, OCCURRENCE};
pub use lang::Lang;

/// The nesting depth past which a file is refused, as Python refuses one that overflows its
/// parser's recursion limit. A provider can write such a file on purpose.
pub const MAX_DEPTH: usize = 1500;

#[derive(Debug, thiserror::Error, PartialEq, Eq)]
pub enum AstError {
    #[error("syntax error at line {line}")]
    Syntax { line: usize },
    #[error("the file nests deeper than {MAX_DEPTH} levels")]
    TooDeep,
    #[error("the grammar could not be loaded: {0}")]
    Grammar(String),
}
