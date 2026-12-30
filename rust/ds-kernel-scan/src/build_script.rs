//! The shapes a listed build script may have.
//!
//! A build script runs at build time and prints directives to cargo, and one of them
//! (`cargo:rustc-cfg=test`) switches on a `cfg` the scan reads as off. Reading what such a script
//! prints, as text or as a syntax tree that follows `concat!`, constants, `include_str!` and
//! `format!` arguments, is a race against everything Rust can assemble a string from (every round
//! of review found another spelling). So a script the policy lists is not read for what it prints:
//! it is held to a closed set of shapes, and anything else is refused. The set is one: a file that
//! is `fn main()` and nothing else, whose body is only `println!` and `print!` calls, each of one
//! plain string literal that is a `cargo:rerun-if-changed=<path>` or a
//! `cargo:rerun-if-env-changed=<name>` line. No other item, attribute, macro, call or expression
//! (so no `include*!`, `concat!`, `format!` argument, constant, `std::process` or `std::env`),
//! and no escape, raw string or line break in the literal that could print another line.
//!
//! A script of this shape can print nothing else, so no other analysis of it is needed.

use std::collections::BTreeSet;

use syn::{Item, ReturnType, Stmt, Visibility};

/// The two directives a listed script may print, with and without the `cargo::` spelling.
const DIRECTIVES: [&str; 2] = ["rerun-if-changed", "rerun-if-env-changed"];

const ALLOWED: &str = "the policy admits only a file that is `fn main()` holding `println!` and `print!` calls, each of one plain string literal (no escape, no raw string) that is `cargo:rerun-if-changed=<path>` or `cargo:rerun-if-env-changed=<name>`";

/// Each a phrase that continues "kernel file <path> ": what is wrong with the shape of the script
/// whose source is `text`. Empty when it is one of the admitted shapes, and also when `text` does
/// not parse (the scan refuses an unparseable file on its own).
pub fn refusals(text: &str) -> BTreeSet<String> {
    let Ok(file) = syn::parse_file(text) else {
        return BTreeSet::new();
    };
    let mut why = BTreeSet::new();
    shape(&file, &mut why);
    why.into_iter()
        .map(|w| format!("is a build script that {w}; {ALLOWED}"))
        .collect()
}

fn shape(file: &syn::File, why: &mut BTreeSet<String>) {
    if file.shebang.is_some() || !file.attrs.is_empty() {
        why.insert("has an attribute or a shebang on the file".to_string());
    }
    let mut mains = 0;
    for item in &file.items {
        match item {
            Item::Fn(function) if function.sig.ident == "main" => {
                mains += 1;
                main_function(function, why);
            }
            _ => {
                why.insert("has an item other than `fn main`".to_string());
            }
        }
    }
    if mains != 1 {
        why.insert(format!("has {mains} `fn main`, not one"));
    }
}

fn main_function(function: &syn::ItemFn, why: &mut BTreeSet<String>) {
    let sig = &function.sig;
    if !function.attrs.is_empty() {
        why.insert("has an attribute on `main`".to_string());
    }
    if !matches!(function.vis, Visibility::Inherited)
        || sig.constness.is_some()
        || sig.asyncness.is_some()
        || sig.unsafety.is_some()
        || sig.abi.is_some()
        || sig.variadic.is_some()
        || !sig.generics.params.is_empty()
        || sig.generics.where_clause.is_some()
        || !sig.inputs.is_empty()
        || !matches!(sig.output, ReturnType::Default)
    {
        why.insert("has a `main` that is not a plain `fn main()`".to_string());
    }
    for statement in &function.block.stmts {
        match statement {
            Stmt::Macro(call) if call.attrs.is_empty() => print_call(&call.mac, why),
            _ => {
                why.insert("has a statement that is not a `println!` or `print!` call".to_string());
            }
        }
    }
}

fn print_call(mac: &syn::Macro, why: &mut BTreeSet<String>) {
    // A macro path is parsed without generic arguments, so a segment has none to look at.
    let path = &mac.path;
    let named = path.leading_colon.is_none()
        && path.segments.len() == 1
        && (path.segments[0].ident == "println" || path.segments[0].ident == "print");
    if !named {
        why.insert("calls a macro other than `println!` or `print!`".to_string());
        return;
    }
    let Ok(literal) = syn::parse2::<syn::LitStr>(mac.tokens.clone()) else {
        why.insert(
            "has a `println!` or `print!` whose argument is not one plain string literal"
                .to_string(),
        );
        return;
    };
    let value = literal.value();
    // The source text of the literal is exactly its value between quotes: an escape (`\x61`,
    // `\u{..}`, `\n`, a line continuation), a raw string and a suffix all make the two differ.
    let plain = literal.token().to_string() == format!("\"{value}\"");
    if !plain {
        why.insert("has a string literal with an escape, a raw string or a suffix".to_string());
        return;
    }
    if !is_rerun_line(&value) {
        why.insert(
            "prints something other than a `cargo:rerun-if-changed` or `cargo:rerun-if-env-changed` line"
                .to_string(),
        );
    }
}

/// `cargo:<directive>=<value>` (or `cargo::`), the directive one of the two and the value only
/// path or variable-name characters: no space, no line break, no `{` that `println!` would read.
fn is_rerun_line(line: &str) -> bool {
    let Some(rest) = line.strip_prefix("cargo:") else {
        return false;
    };
    let rest = rest.strip_prefix(':').unwrap_or(rest);
    let Some((directive, value)) = rest.split_once('=') else {
        return false;
    };
    DIRECTIVES.contains(&directive)
        && !value.is_empty()
        && value
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '/' | '-'))
}
