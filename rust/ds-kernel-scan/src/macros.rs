//! The macros the scan reads, and how it reads their arguments.
//!
//! A macro call is a token stream until something parses it, and what is in it is code the
//! compiler will compile: `format!("{}", std::fs::read(p)?)`, `assert!(std::process::Command::
//! new(c).status().is_ok())`. So a macro is read only when this file has a grammar for it, the
//! arguments are parsed with that grammar as expressions and patterns, and those are scanned like
//! any other code. Every other macro is refused, because it may expand to anything.
//!
//! The standard macros here have an argument list a grammar can read. Not here, and so refused:
//! `thread_local!` (its body is items with initialisers), `include!` (it takes source from
//! elsewhere), `asm!`, `global_asm!`, `macro_rules!` and every macro a dependency defines except
//! `serde_json::json!` and `rusqlite::params!` (a list of expressions, each borrowed as a value to
//! bind: the kernel crates that query SQLite write their parameters with it).

use syn::parse::{ParseStream, Parser};
use syn::punctuated::Punctuated;
use syn::{token, Expr, LitStr, Pat, Token};

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Grammar {
    /// A comma-separated list of expressions: `format!`, `assert_eq!`, `write!`, `concat!`.
    Exprs,
    /// `vec![a, b]` and `vec![x; n]`.
    Vec,
    /// `matches!(expr, pattern if guard)`.
    Matches,
    /// `serde_json::json!`: JSON syntax with expressions interpolated.
    Json,
    /// A macro whose argument is not code: `cfg!(unix)`, `stringify!(..)`, `compile_error!(..)`.
    Silent,
    /// `include_str!` and `include_bytes!`: a literal path to a file inside the crate.
    IncludeData(&'static str),
    /// `include!`: source from elsewhere.
    Include,
    /// `asm!`, `global_asm!`, `naked_asm!`.
    Assembly,
}

/// The grammar of a standard macro by name.
pub fn std_macro(name: &str) -> Option<Grammar> {
    Some(match name {
        "format" | "print" | "println" | "eprint" | "eprintln" | "write" | "writeln"
        | "format_args" | "panic" | "unreachable" | "todo" | "unimplemented" | "assert"
        | "assert_eq" | "assert_ne" | "debug_assert" | "debug_assert_eq" | "debug_assert_ne"
        | "dbg" | "concat" | "env" | "option_env" | "line" | "file" | "column" | "module_path" => {
            Grammar::Exprs
        }
        "vec" => Grammar::Vec,
        "matches" => Grammar::Matches,
        "cfg" | "stringify" | "compile_error" => Grammar::Silent,
        "include_str" => Grammar::IncludeData("include_str"),
        "include_bytes" => Grammar::IncludeData("include_bytes"),
        "include" => Grammar::Include,
        "asm" | "global_asm" | "naked_asm" => Grammar::Assembly,
        _ => return None,
    })
}

/// The grammar of a macro by the full path it resolves to, or `None` when the scan does not read it.
pub fn grammar_of(path: &[String]) -> Option<Grammar> {
    match path {
        [root, name] if matches!(root.as_str(), "std" | "core" | "alloc") => std_macro(name),
        [root, arch, name]
            if matches!(root.as_str(), "std" | "core")
                && arch == "arch"
                && matches!(name.as_str(), "asm" | "global_asm" | "naked_asm") =>
        {
            Some(Grammar::Assembly)
        }
        [krate, name] if krate == "serde_json" && name == "json" => Some(Grammar::Json),
        [krate, name] if krate == "rusqlite" && name == "params" => Some(Grammar::Exprs),
        _ => None,
    }
}

/// What a grammar read out of a macro's arguments: the code to scan.
#[derive(Default)]
pub struct Parsed {
    pub exprs: Vec<Expr>,
    pub pats: Vec<Pat>,
}

pub fn parse(grammar: Grammar, tokens: proc_macro2::TokenStream) -> syn::Result<Parsed> {
    let mut out = Parsed::default();
    match grammar {
        Grammar::Exprs => {
            let list = Punctuated::<Expr, Token![,]>::parse_terminated.parse2(tokens)?;
            out.exprs.extend(list);
        }
        Grammar::Vec => {
            let exprs = (|input: ParseStream| vec_args(input)).parse2(tokens)?;
            out.exprs = exprs;
        }
        Grammar::Matches => {
            (|input: ParseStream| matches_args(input, &mut out)).parse2(tokens)?;
        }
        Grammar::Json => {
            (|input: ParseStream| {
                json_value(input, &mut out.exprs)?;
                if input.is_empty() {
                    Ok(())
                } else {
                    Err(input.error("unexpected tokens after the JSON value"))
                }
            })
            .parse2(tokens)?;
        }
        Grammar::Silent | Grammar::IncludeData(_) | Grammar::Include | Grammar::Assembly => {}
    }
    Ok(out)
}

/// The literal path of `include_str!("..")` / `include_bytes!("..")`, or `None` when the argument is
/// anything else.
pub fn include_literal(tokens: proc_macro2::TokenStream) -> Option<String> {
    let parser = |input: ParseStream| {
        let lit: LitStr = input.parse()?;
        let _ = input.parse::<Option<Token![,]>>()?;
        if input.is_empty() {
            Ok(lit.value())
        } else {
            Err(input.error("more than one argument"))
        }
    };
    parser.parse2(tokens).ok()
}

fn vec_args(input: ParseStream) -> syn::Result<Vec<Expr>> {
    let mut out = Vec::new();
    if input.is_empty() {
        return Ok(out);
    }
    out.push(input.parse()?);
    if input.peek(Token![;]) {
        input.parse::<Token![;]>()?;
        out.push(input.parse()?);
    } else {
        while input.peek(Token![,]) {
            input.parse::<Token![,]>()?;
            if input.is_empty() {
                break;
            }
            out.push(input.parse()?);
        }
    }
    if input.is_empty() {
        Ok(out)
    } else {
        Err(input.error("unexpected tokens in the list"))
    }
}

fn matches_args(input: ParseStream, out: &mut Parsed) -> syn::Result<()> {
    out.exprs.push(input.parse()?);
    input.parse::<Token![,]>()?;
    out.pats.push(Pat::parse_multi_with_leading_vert(input)?);
    if input.peek(Token![if]) {
        input.parse::<Token![if]>()?;
        out.exprs.push(input.parse()?);
    }
    let _ = input.parse::<Option<Token![,]>>()?;
    if input.is_empty() {
        Ok(())
    } else {
        Err(input.error("unexpected tokens after the pattern"))
    }
}

/// `serde_json::json!` syntax: `null`, `true`, `false`, `[v, ..]`, `{ key: v, .. }` and any
/// expression; the interpolated expressions are collected.
fn json_value(input: ParseStream, out: &mut Vec<Expr>) -> syn::Result<()> {
    if input.peek(token::Bracket) {
        let content;
        syn::bracketed!(content in input);
        while !content.is_empty() {
            json_value(&content, out)?;
            if content.is_empty() {
                break;
            }
            content.parse::<Token![,]>()?;
        }
    } else if input.peek(token::Brace) {
        let content;
        syn::braced!(content in input);
        while !content.is_empty() {
            out.push(content.parse()?);
            content.parse::<Token![:]>()?;
            json_value(&content, out)?;
            if content.is_empty() {
                break;
            }
            content.parse::<Token![,]>()?;
        }
    } else {
        out.push(input.parse()?);
    }
    Ok(())
}
