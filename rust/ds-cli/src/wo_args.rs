//! The part of Python's argparse contract a routed `ds work-order` command takes, and nothing
//! else.
//!
//! `ds [--home H] work-order COMMAND [OPERANDS] [OPTIONS]`. argparse accepts more than this
//! (option abbreviations, `--flag=value` for any flag, repeated options, `--`, a value that
//! begins with a dash or looks like a negative number, options before the operands or after),
//! and in some of those cases it exits 2 with a usage message. [`parse`] accepts only the
//! spellings whose meaning is the same in Python, and returns `None` for everything else, which
//! `compat` turns into "exit 78, Python answers" BEFORE anything is read or written:
//!
//! * `--home` only BEFORE the command (after it the sub-parser does not know it and Python
//!   exits 2); no other global option;
//! * every option spelled in full (`--reason`, never `--rea`), as `--option value` or
//!   `--option=value`; a switch takes no value;
//! * no option repeated, no operand or value that begins with `-`, no `--`;
//! * exactly the operands the command defines, a required option present, a `choices` option
//!   one of its choices, an integer operand written as ASCII digits that fit a signed 64-bit
//!   column.

use std::collections::HashMap;

/// One option of a command.
pub struct Opt {
    /// The name the result is looked up by.
    pub name: &'static str,
    /// The one accepted spelling.
    pub flag: &'static str,
    /// True: takes a value; false: a switch.
    pub value: bool,
    pub required: bool,
    /// When set, the value must be one of these (argparse `choices=`).
    pub choices: Option<&'static [&'static str]>,
}

/// The kind of a positional operand.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Operand {
    Text,
    /// `type=int`.
    Int,
}

/// The shape of one command line.
pub struct Shape {
    /// The command words after the global options (`work-order`, `block`).
    pub words: &'static [&'static str],
    pub operands: &'static [Operand],
    pub options: &'static [Opt],
}

/// A command line that matched a [`Shape`].
#[derive(Debug, PartialEq, Eq)]
pub struct Parsed {
    pub home: Option<String>,
    pub operands: Vec<String>,
    values: HashMap<&'static str, String>,
    switches: Vec<&'static str>,
}

impl Parsed {
    /// The value of a value option, if it was given.
    pub fn value(&self, name: &str) -> Option<&str> {
        self.values.get(name).map(String::as_str)
    }

    /// Whether a switch was given. Only the tests ask so far; the commands that take a switch
    /// (`drain-gaps --apply`) route in a later batch.
    #[cfg(test)]
    pub fn switch(&self, name: &str) -> bool {
        self.switches.contains(&name)
    }

    /// An `Int` operand as the number Python's `int()` reads.
    pub fn int(&self, index: usize) -> i64 {
        self.operands[index]
            .parse()
            .expect("an Int operand was validated by parse")
    }
}

fn dashed(arg: &str) -> bool {
    arg.starts_with('-')
}

/// `int(text)` for the spellings accepted here: ASCII digits only (so no sign, no spaces, no
/// underscores, no other script's digits), within a signed 64-bit integer.
fn plain_int(text: &str) -> bool {
    !text.is_empty() && text.bytes().all(|b| b.is_ascii_digit()) && text.parse::<i64>().is_ok()
}

/// Parse `args` (the words after `ds`) as `shape`, or `None` when they are anything else.
pub fn parse(args: &[String], shape: &Shape) -> Option<Parsed> {
    let mut it = args.iter().peekable();
    let mut home: Option<String> = None;
    // Global options come first.
    while let Some(arg) = it.peek() {
        if arg.as_str() == "--home" {
            it.next();
            let value = it.next()?;
            if home.is_some() || dashed(value) {
                return None;
            }
            home = Some(value.clone());
        } else if let Some(value) = arg.strip_prefix("--home=") {
            if home.is_some() || dashed(value) {
                return None;
            }
            home = Some(value.to_string());
            it.next();
        } else {
            break;
        }
    }
    for word in shape.words {
        if it.next()?.as_str() != *word {
            return None;
        }
    }
    let mut operands = Vec::new();
    let mut values: HashMap<&'static str, String> = HashMap::new();
    let mut switches: Vec<&'static str> = Vec::new();
    while let Some(arg) = it.next() {
        if !dashed(arg) {
            operands.push(arg.clone());
            continue;
        }
        let (flag, inline) = match arg.split_once('=') {
            Some((flag, value)) if arg.starts_with("--") => (flag, Some(value)),
            _ => (arg.as_str(), None),
        };
        let opt = shape.options.iter().find(|o| o.flag == flag)?;
        if values.contains_key(opt.name) || switches.contains(&opt.name) {
            return None;
        }
        if opt.value {
            let value = match inline {
                Some(v) => v.to_string(),
                None => it.next()?.clone(),
            };
            if dashed(&value) || opt.choices.is_some_and(|c| !c.contains(&value.as_str())) {
                return None;
            }
            values.insert(opt.name, value);
        } else {
            if inline.is_some() {
                return None;
            }
            switches.push(opt.name);
        }
    }
    if operands.len() != shape.operands.len() {
        return None;
    }
    for (text, kind) in operands.iter().zip(shape.operands) {
        if *kind == Operand::Int && !plain_int(text) {
            return None;
        }
    }
    if shape
        .options
        .iter()
        .any(|o| o.required && !values.contains_key(o.name) && !switches.contains(&o.name))
    {
        return None;
    }
    Some(Parsed {
        home,
        operands,
        values,
        switches,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    const BLOCK: Shape = Shape {
        words: &["work-order", "block"],
        operands: &[Operand::Text],
        options: &[Opt {
            name: "reason",
            flag: "--reason",
            value: true,
            required: true,
            choices: None,
        }],
    };
    const ORDER: Shape = Shape {
        words: &["work-order", "set-order"],
        operands: &[Operand::Text, Operand::Int],
        options: &[],
    };
    const MODE: Shape = Shape {
        words: &["work-order", "mode"],
        operands: &[],
        options: &[
            Opt {
                name: "kind",
                flag: "--kind",
                value: true,
                required: false,
                choices: Some(&["a", "b"]),
            },
            Opt {
                name: "apply",
                flag: "--apply",
                value: false,
                required: false,
                choices: None,
            },
        ],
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
        // The option may come first, and `=` joins the value.
        let p = parse(
            &a(&["--home=H", "work-order", "block", "--reason=why", "w1"]),
            &BLOCK,
        )
        .unwrap();
        assert_eq!(
            (p.home.as_deref(), p.value("reason")),
            (Some("H"), Some("why"))
        );
        // An empty value and an empty operand are values.
        let p = parse(&a(&["work-order", "block", "", "--reason", ""]), &BLOCK).unwrap();
        assert_eq!((p.operands[0].as_str(), p.value("reason")), ("", Some("")));
        let p = parse(&a(&["work-order", "set-order", "w1", "0070"]), &ORDER).unwrap();
        assert_eq!(p.int(1), 70);
        let p = parse(&a(&["work-order", "mode", "--apply", "--kind=b"]), &MODE).unwrap();
        assert!(p.switch("apply"));
        assert_eq!(p.value("kind"), Some("b"));
    }

    #[test]
    fn everything_argparse_would_interpret_differently_is_refused() {
        let block = |extra: &[&str]| {
            let mut v = vec!["work-order", "block"];
            v.extend_from_slice(extra);
            parse(&a(&v), &BLOCK)
        };
        // an abbreviation, an unknown flag, a repeated option, a dangling value, a missing
        // required option, a short flag
        assert_eq!(block(&["w1", "--rea", "x"]), None);
        assert_eq!(block(&["w1", "--nope", "x", "--reason", "y"]), None);
        assert_eq!(block(&["w1", "--reason", "a", "--reason", "b"]), None);
        assert_eq!(block(&["w1", "--reason"]), None);
        assert_eq!(block(&["w1"]), None);
        assert_eq!(block(&["w1", "-r", "x"]), None);
        assert_eq!(block(&["w1", "-h"]), None);
        // a value or an operand that begins with a dash, `--`
        assert_eq!(block(&["w1", "--reason", "-x"]), None);
        assert_eq!(block(&["w1", "--reason=-x"]), None);
        assert_eq!(block(&["-w1", "--reason", "x"]), None);
        assert_eq!(block(&["--", "w1", "--reason", "x"]), None);
        // a missing or extra operand
        assert_eq!(block(&["--reason", "x"]), None);
        assert_eq!(block(&["w1", "w2", "--reason", "x"]), None);
        // --home after the command (Python: exit 2), repeated, dangling, dashed, another global
        assert_eq!(block(&["w1", "--reason", "x", "--home", "H"]), None);
        for line in [
            &[
                "--home",
                "A",
                "--home",
                "B",
                "work-order",
                "block",
                "w",
                "--reason",
                "x",
            ][..],
            &["--home"],
            &[
                "--home",
                "--debug",
                "work-order",
                "block",
                "w",
                "--reason",
                "x",
            ],
            &["--debug", "work-order", "block", "w", "--reason", "x"],
            &[
                "--source-root",
                "S",
                "work-order",
                "block",
                "w",
                "--reason",
                "x",
            ],
            &["work-order", "unblock", "w"],
            &["work-order"],
            &[],
        ] {
            assert_eq!(parse(&a(line), &BLOCK), None, "{line:?}");
        }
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
    fn choices_and_switches_are_strict() {
        assert_eq!(
            parse(&a(&["work-order", "mode", "--kind", "c"]), &MODE),
            None
        );
        assert_eq!(parse(&a(&["work-order", "mode", "--apply=1"]), &MODE), None);
        assert_eq!(
            parse(&a(&["work-order", "mode", "--apply", "--apply"]), &MODE),
            None
        );
    }
}
