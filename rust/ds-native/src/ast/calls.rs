//! The names a function calls: the last segment of the callee of every call expression in it,
//! so `a.b.c()`, `a::b::c()` and `c()` are all a call to `c`. A name is not resolved to a
//! definition here; the context packet does that against the repository.

use std::collections::BTreeSet;

use tree_sitter::Node;

use super::lang::Lang;

fn text<'a>(n: Node<'_>, src: &'a [u8]) -> &'a str {
    n.utf8_text(src).unwrap_or("")
}

/// The name a callee expression ends in, if it ends in one.
fn callee_name<'a>(lang: Lang, f: Node<'_>, src: &'a [u8]) -> Option<&'a str> {
    let by_field = |field: &str| f.child_by_field_name(field).map(|n| text(n, src));
    match (lang, f.kind()) {
        (_, "identifier") => Some(text(f, src)),
        (Lang::Python, "attribute") => by_field("attribute"),
        (Lang::Rust, "scoped_identifier") => by_field("name"),
        (Lang::Rust, "field_expression") => by_field("field"),
        (Lang::Rust, "generic_function") => f
            .child_by_field_name("function")
            .and_then(|g| callee_name(lang, g, src)),
        (Lang::JavaScript | Lang::TypeScript | Lang::Tsx, "member_expression") => {
            by_field("property")
        }
        _ => None,
    }
}

/// Sorted, without repeats. `outer` includes a Python decorator, which is a call made when the
/// function is defined.
pub(crate) fn calls_in(lang: Lang, outer: Node<'_>, src: &[u8]) -> Vec<String> {
    let mut names = BTreeSet::new();
    let mut stack = vec![outer];
    while let Some(n) = stack.pop() {
        let callee = match (lang, n.kind()) {
            (Lang::Python, "call") => n.child_by_field_name("function"),
            (Lang::Rust, "call_expression") => n.child_by_field_name("function"),
            (
                Lang::JavaScript | Lang::TypeScript | Lang::Tsx,
                "call_expression" | "new_expression",
            ) => n
                .child_by_field_name("function")
                .or_else(|| n.child_by_field_name("constructor")),
            _ => None,
        };
        if let Some(name) = callee.and_then(|c| callee_name(lang, c, src)) {
            names.insert(name.to_string());
        }
        for i in 0..n.child_count() {
            if let Some(c) = n.child(i) {
                stack.push(c);
            }
        }
    }
    names.into_iter().collect()
}
