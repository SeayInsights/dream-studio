//! The argparse contract these commands carry, and nothing wider.
//!
//! Python's `argparse` accepts abbreviated options (`--proj` for `--project-id`), `--opt=value`,
//! options and positionals in any order, values that look like options after `--`, ints with
//! signs, spaces and underscores, and it answers a mistake with a usage message and exit 2. A
//! port that tried to be all of that would be a second argparse. This parser takes exactly
//! these shapes and returns `None` for everything else, which the caller turns into "Python
//! answers" (exit 78, nothing read or written):
//!
//! * `--name value` and `--name=value` for a declared option, the full spelling only;
//! * a declared flag (`store_true`) on its own, never with `=value`;
//! * positionals: any token that does not start with `-` (a lone `-` is declined too);
//! * a value never starts with `-` (argparse would read it as an option, or as a negative
//!   number depending on the parser; either way Python decides);
//! * an option given twice is declined (argparse keeps the last; not carried);
//! * `--`, `-h`, `--help` and every single-dash token are declined.

use std::collections::BTreeMap;

/// What an option takes.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Kind {
    /// `store_true`.
    Flag,
    /// One value.
    Value,
}

#[derive(Clone, Copy)]
pub struct Opt {
    pub name: &'static str,
    pub kind: Kind,
}

pub const fn value(name: &'static str) -> Opt {
    Opt {
        name,
        kind: Kind::Value,
    }
}

pub const fn flag(name: &'static str) -> Opt {
    Opt {
        name,
        kind: Kind::Flag,
    }
}

/// The result of a successful parse.
#[derive(Debug, Default)]
pub struct Parsed {
    values: BTreeMap<&'static str, String>,
    flags: Vec<&'static str>,
    pub positionals: Vec<String>,
}

impl Parsed {
    pub fn value(&self, name: &str) -> Option<&str> {
        self.values.get(name).map(String::as_str)
    }

    pub fn flag(&self, name: &str) -> bool {
        self.flags.contains(&name)
    }
}

/// Parse `args` against `opts` and exactly `positionals` positional arguments.
pub fn parse(args: &[String], opts: &[Opt], positionals: usize) -> Option<Parsed> {
    let mut out = Parsed::default();
    let mut it = args.iter();
    while let Some(token) = it.next() {
        if let Some(rest) = token.strip_prefix("--") {
            if rest.is_empty() {
                return None;
            }
            let (name, inline) = match rest.split_once('=') {
                Some((n, v)) => (n, Some(v.to_string())),
                None => (rest, None),
            };
            let opt = opts
                .iter()
                .find(|o| o.name.strip_prefix("--") == Some(name))?;
            match opt.kind {
                Kind::Flag => {
                    if inline.is_some() || out.flags.contains(&opt.name) {
                        return None;
                    }
                    out.flags.push(opt.name);
                }
                Kind::Value => {
                    if out.values.contains_key(opt.name) {
                        return None;
                    }
                    let value = match inline {
                        Some(v) => v,
                        None => it.next()?.clone(),
                    };
                    if value.starts_with('-') {
                        return None;
                    }
                    out.values.insert(opt.name, value);
                }
            }
        } else if token.starts_with('-') {
            return None;
        } else {
            out.positionals.push(token.clone());
        }
    }
    (out.positionals.len() == positionals).then_some(out)
}

/// An `int` argument as `type=int` reads it, for the one spelling this port carries: ASCII
/// digits only, and small enough that no integer type here could overflow. Python also takes
/// a sign, surrounding space, underscores and other scripts' digits; those are declined.
pub fn small_int(text: &str) -> Option<u64> {
    if text.is_empty() || text.len() > 18 || !text.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    text.parse().ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn a(list: &[&str]) -> Vec<String> {
        list.iter().map(|s| s.to_string()).collect()
    }

    const OPTS: &[Opt] = &[value("--source"), flag("--all"), value("--limit")];

    #[test]
    fn the_carried_shapes_parse() {
        let p = parse(&a(&["--source", "x", "--all", "--limit=5", "pos"]), OPTS, 1).unwrap();
        assert_eq!(p.value("--source"), Some("x"));
        assert_eq!(p.value("--limit"), Some("5"));
        assert!(p.flag("--all"));
        assert_eq!(p.positionals, ["pos"]);
        // Order does not matter, and an empty value is a value.
        let p = parse(&a(&["pos", "--source", ""]), OPTS, 1).unwrap();
        assert_eq!(p.value("--source"), Some(""));
    }

    #[test]
    fn everything_argparse_would_decide_is_declined() {
        for bad in [
            &["--sour", "x"][..],                // abbreviation
            &["--source"],                       // missing value
            &["--source", "-x"],                 // option-looking value
            &["--source", "a", "--source", "b"], // repeated
            &["--all=1"],                        // flag with a value
            &["-h"],
            &["--help"],
            &["--"],
            &["-"],
            &["-a"],
            &["--unknown"],
        ] {
            assert!(parse(&a(bad), OPTS, 0).is_none(), "{bad:?}");
        }
        // Wrong number of positionals.
        assert!(parse(&a(&[]), OPTS, 1).is_none());
        assert!(parse(&a(&["a", "b"]), OPTS, 1).is_none());
    }

    #[test]
    fn ints_are_plain_digits_only() {
        assert_eq!(small_int("50"), Some(50));
        assert_eq!(small_int("007"), Some(7));
        for bad in [
            "",
            "-1",
            "+1",
            " 1",
            "1_0",
            "1.0",
            "٣",
            "1234567890123456789",
        ] {
            assert_eq!(small_int(bad), None, "{bad:?}");
        }
    }
}
