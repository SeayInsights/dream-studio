//! `cfg` evaluation for "is this compiled into some build that is not a test build".
//!
//! A name is read as rustc reads it: `all`, `any`, `not`, `test` and the rest are the same name
//! written with or without `r#` (`r#not(r#test)` is `not(test)`), except that `true` and `false`
//! are keywords, so the literals are `true` and `false` and `r#true` and `r#false` are ordinary
//! names that nothing defines. rustc evaluates those false; the scan reads them as unknown, which
//! keeps the node (unknown is the safe answer: a build script is what could define a name, and the
//! gate refuses one that the policy does not list).
//!
//! `test` is off. Every other predicate (`unix`, `feature = ".."`, `target_os = ".."`,
//! `debug_assertions`, anything unknown) may be on or off, so it is *unknown*, and a node whose
//! predicate is unknown is kept: it is compiled in some build. A node is dropped only when its
//! predicate is false whatever the unknown ones are (`test`, `all(test, unix)`,
//! `not(not(test))`, `any()`), the three-valued logic being Kleene's. `not(test)`, `any(test,
//! unix)` and `all()` are compiled and are kept.

use proc_macro2::{Ident, TokenStream};
use syn::parse::{ParseStream, Parser};
use syn::punctuated::Punctuated;
use syn::{Attribute, LitBool, Meta, Token};

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Tri {
    False,
    True,
    Unknown,
}

impl Tri {
    fn not(self) -> Tri {
        match self {
            Tri::False => Tri::True,
            Tri::True => Tri::False,
            Tri::Unknown => Tri::Unknown,
        }
    }

    fn and(self, other: Tri) -> Tri {
        match (self, other) {
            (Tri::False, _) | (_, Tri::False) => Tri::False,
            (Tri::True, Tri::True) => Tri::True,
            _ => Tri::Unknown,
        }
    }

    fn or(self, other: Tri) -> Tri {
        match (self, other) {
            (Tri::True, _) | (_, Tri::True) => Tri::True,
            (Tri::False, Tri::False) => Tri::False,
            _ => Tri::Unknown,
        }
    }
}

/// The comma-separated metas of a parenthesised attribute argument list, or `None` when the
/// tokens are not a list of metas.
pub fn meta_list(tokens: &TokenStream) -> Option<Vec<Meta>> {
    let parser =
        |input: ParseStream| Punctuated::<Meta, Token![,]>::parse_terminated_with(input, element);
    parser
        .parse2(tokens.clone())
        .ok()
        .map(|list| list.into_iter().collect())
}

/// One element of an argument list: a `Meta`, or the literal `true` or `false`. A `Meta` will not
/// read a keyword as a name, so the literal is built into the path it stands for, the name `true`
/// (`false`); `r#true` is read as the name it is, with its `r#`.
fn element(input: ParseStream) -> syn::Result<Meta> {
    if input.peek(LitBool) {
        let literal: LitBool = input.parse()?;
        let word = if literal.value { "true" } else { "false" };
        return Ok(Meta::Path(syn::Path::from(Ident::new(
            word,
            literal.span(),
        ))));
    }
    input.parse()
}

/// The name a one-segment path is. `r#` is not part of a name (`r#cfg` is `cfg`, `r#test` is
/// `test`), except on the keywords `true` and `false`: `r#true` is a name of its own, kept with its
/// `r#`, which the evaluator does not know.
fn ident_of(path: &syn::Path) -> Option<String> {
    let name = path.get_ident()?.to_string();
    match name.strip_prefix("r#") {
        Some("true") | Some("false") => Some(name),
        Some(plain) => Some(plain.to_string()),
        None => Some(name),
    }
}

/// The value of a cfg predicate when `test` is off and every other option is unknown.
pub fn eval(meta: &Meta) -> Tri {
    match meta {
        Meta::Path(path) => match ident_of(path).as_deref() {
            Some("test") | Some("false") => Tri::False,
            Some("true") => Tri::True,
            _ => Tri::Unknown,
        },
        Meta::NameValue(_) => Tri::Unknown,
        Meta::List(list) => {
            let Some(args) = meta_list(&list.tokens) else {
                return Tri::Unknown;
            };
            match ident_of(&list.path).as_deref() {
                Some("all") => args.iter().fold(Tri::True, |acc, m| acc.and(eval(m))),
                Some("any") => args.iter().fold(Tri::False, |acc, m| acc.or(eval(m))),
                Some("not") if args.len() == 1 => eval(&args[0]).not(),
                _ => Tri::Unknown,
            }
        }
    }
}

fn is_named(path: &syn::Path, name: &str) -> bool {
    ident_of(path).as_deref() == Some(name)
}

/// The attributes that `cfg_attr(predicate, attr, ..)` applies. Those whose predicate is false are
/// never applied; one that is true or unknown may be, so it is read as applied (a node an
/// unknown `cfg_attr` marks `cfg(test)` is compiled in the builds where it does not apply).
fn applied(list: &syn::MetaList) -> Vec<Meta> {
    let Some(mut args) = meta_list(&list.tokens) else {
        return Vec::new();
    };
    if args.is_empty() {
        return Vec::new();
    }
    let predicate = args.remove(0);
    if eval(&predicate) == Tri::False {
        return Vec::new();
    }
    args
}

/// Is this attribute, once `cfg_attr` is expanded, one that removes the node from every build
/// that is not a test build: `cfg(..)` that is false, `cfg_attr(true, cfg(test))`, `#[test]`,
/// `#[bench]` (a test function is compiled only for `cargo test`)? `#[test]` and `#[bench]` are
/// names in the macro namespace, which an import can take (`use evil::test;`): they remove the node
/// only while `test_builtin` says they are the compiler's.
fn meta_removes(meta: &Meta, test_builtin: bool) -> bool {
    match meta {
        Meta::Path(path) => test_builtin && (is_named(path, "test") || is_named(path, "bench")),
        Meta::NameValue(_) => false,
        Meta::List(list) if is_named(&list.path, "cfg") => match meta_list(&list.tokens) {
            Some(args) if args.len() == 1 => eval(&args[0]) == Tri::False,
            _ => false,
        },
        Meta::List(list) if is_named(&list.path, "cfg_attr") => {
            let Some(mut args) = meta_list(&list.tokens) else {
                return false;
            };
            if args.is_empty() {
                return false;
            }
            let predicate = args.remove(0);
            // Only a predicate that is certainly true applies the attribute in every build.
            eval(&predicate) == Tri::True && args.iter().any(|m| meta_removes(m, test_builtin))
        }
        Meta::List(_) => false,
    }
}

/// Do the attributes of a node remove it from every non-test build?
pub fn removed(attrs: &[Attribute], test_builtin: bool) -> bool {
    attrs.iter().any(|a| meta_removes(&a.meta, test_builtin))
}

/// Every attribute of a node with `cfg_attr` expanded, the unknown predicates read as applied.
pub fn expanded(attrs: &[Attribute]) -> Vec<Meta> {
    let mut out = Vec::new();
    for attr in attrs {
        expand(&attr.meta, &mut out);
    }
    out
}

fn expand(meta: &Meta, out: &mut Vec<Meta>) {
    match meta {
        Meta::List(list) if is_named(&list.path, "cfg_attr") => {
            for inner in applied(list) {
                expand(&inner, out);
            }
        }
        other => out.push(other.clone()),
    }
}
