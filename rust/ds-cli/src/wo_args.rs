//! The part of Python's argparse contract a routed `ds work-order` command takes, on top of
//! the one parser every routed command shares.
//!
//! The strict argparse subset (`--home` first, options in full, nothing repeated, no dashed
//! value or operand, no `--`) is [`ds_queries::args::parse`]; a command here declares the same
//! [`ds_queries::args::Shape`] and adds what argparse checks after parsing: options that are
//! `required=True`, options with `choices=`, and operands with `type=int`. A line that fails
//! any of them is `None`, which `compat` turns into "exit 78, Python answers" BEFORE anything
//! is read or written.

use ds_queries::args;
pub use ds_queries::args::{Opt, Parsed};

/// A shared [`args::Shape`] plus what argparse validates afterwards.
pub struct Shape {
    pub core: args::Shape,
    /// Options that must be present (`required=True`).
    pub required: &'static [&'static str],
    /// `(option name, choices)`: the value must be one of them (`choices=`).
    pub choices: &'static [(&'static str, &'static [&'static str])],
    /// Indexes of the operands that are `type=int`.
    pub int_operands: &'static [usize],
}

/// `int(text)` for the spellings accepted here: ASCII digits only (so no sign, no spaces, no
/// underscores, no other script's digits), within a signed 64-bit integer.
fn plain_int(text: &str) -> bool {
    !text.is_empty() && text.bytes().all(|b| b.is_ascii_digit()) && text.parse::<i64>().is_ok()
}

/// Parse `argv` (the words after `ds`) as `shape`, or `None` when they are anything else.
pub fn parse(argv: &[String], shape: &Shape) -> Option<Parsed> {
    let parsed = args::parse(argv, &shape.core)?;
    for name in shape.required {
        if parsed.value(name).is_none() && !parsed.switch(name) {
            return None;
        }
    }
    for (name, choices) in shape.choices {
        if parsed.value(name).is_some_and(|v| !choices.contains(&v)) {
            return None;
        }
    }
    for index in shape.int_operands {
        if !plain_int(&parsed.operands[*index]) {
            return None;
        }
    }
    Some(parsed)
}

/// An `int` operand as the number Python's `int()` reads (validated by [`parse`]).
pub fn int(parsed: &Parsed, index: usize) -> i64 {
    parsed.operands[index]
        .parse()
        .expect("an int operand was validated by parse")
}

#[cfg(test)]
mod tests {
    use super::*;

    const BLOCK: Shape = Shape {
        core: args::Shape {
            words: &["work-order", "block"],
            operands: 1,
            options: &[Opt {
                name: "reason",
                spellings: &["--reason"],
                value: true,
            }],
        },
        required: &["reason"],
        choices: &[],
        int_operands: &[],
    };
    const ORDER: Shape = Shape {
        core: args::Shape {
            words: &["work-order", "set-order"],
            operands: 2,
            options: &[],
        },
        required: &[],
        choices: &[],
        int_operands: &[1],
    };
    const MODE: Shape = Shape {
        core: args::Shape {
            words: &["work-order", "mode"],
            operands: 0,
            options: &[
                Opt {
                    name: "kind",
                    spellings: &["--kind"],
                    value: true,
                },
                Opt {
                    name: "apply",
                    spellings: &["--apply"],
                    value: false,
                },
            ],
        },
        required: &["kind"],
        choices: &[("kind", &["a", "b"])],
        int_operands: &[],
    };

    fn a(list: &[&str]) -> Vec<String> {
        list.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn the_exact_spellings_parse() {
        let p = parse(
            &a(&[
                "--home",
                "H",
                "work-order",
                "block",
                "w1",
                "--reason",
                "why",
            ]),
            &BLOCK,
        )
        .unwrap();
        assert_eq!(p.home.as_deref(), Some("H"));
        assert_eq!(p.operands, vec!["w1"]);
        assert_eq!(p.value("reason"), Some("why"));
        // An empty value and an empty operand are values.
        let p = parse(&a(&["work-order", "block", "", "--reason", ""]), &BLOCK).unwrap();
        assert_eq!((p.operands[0].as_str(), p.value("reason")), ("", Some("")));
        let p = parse(&a(&["work-order", "set-order", "w1", "0070"]), &ORDER).unwrap();
        assert_eq!(int(&p, 1), 70);
        let p = parse(&a(&["work-order", "mode", "--apply", "--kind=b"]), &MODE).unwrap();
        assert!(p.switch("apply"));
        assert_eq!(p.value("kind"), Some("b"));
    }

    #[test]
    fn a_required_option_must_be_given() {
        assert_eq!(parse(&a(&["work-order", "block", "w1"]), &BLOCK), None);
        assert_eq!(parse(&a(&["work-order", "mode", "--apply"]), &MODE), None);
    }

    #[test]
    fn integers_are_only_the_plain_spelling() {
        for good in ["0", "10", "007", "9223372036854775807"] {
            assert!(parse(&a(&["work-order", "set-order", "w", good]), &ORDER).is_some());
        }
        for bad in [
            "-5",
            "+5",
            " 5",
            "5 ",
            "1_0",
            "5.0",
            "0x10",
            "",
            "\u{663}",
            "9223372036854775808",
            "99999999999999999999",
        ] {
            assert_eq!(
                parse(&a(&["work-order", "set-order", "w", bad]), &ORDER),
                None,
                "{bad:?}"
            );
        }
    }

    #[test]
    fn choices_are_strict() {
        assert_eq!(
            parse(&a(&["work-order", "mode", "--kind", "c"]), &MODE),
            None
        );
        assert!(parse(&a(&["work-order", "mode", "--kind", "a"]), &MODE).is_some());
    }
}
