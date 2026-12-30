//! The part of Python's argparse contract a routed query takes, and nothing else.
//!
//! `ds [--home H] GROUP COMMAND [OPERANDS] [OPTIONS]`. argparse accepts more than this (option
//! abbreviations, `--flag=value` for any flag, repeated options, `--`, a value that begins
//! with a dash, options before the operands or after), and in some of those cases it exits 2
//! with a usage message. This parser accepts only spellings whose meaning is unambiguous and
//! the same in Python, and returns `None` for everything else, which becomes "exit 78, Python
//! answers" before a database is opened:
//!
//! * `--home` only BEFORE the command (after it the sub-parser does not know it and Python
//!   exits 2);
//! * every option spelled in full (`--project`, never `--proj`), as `--option value` or
//!   `--option=value`; a switch takes no value; `-v` where Python defines it;
//! * no option repeated, unless its name ends in `[]` (argparse `action="append"`: every
//!   occurrence is kept, in order, see [`Parsed::values`]), no operand or value that begins with `-`, no `--`;
//! * exactly the operands the command defines.

use std::collections::HashMap;

/// One option of a command.
pub struct Opt {
    /// The name the result is looked up by. A name ending in `[]` is an option argparse lets
    /// repeat (`action="append"`).
    pub name: &'static str,
    /// Every accepted spelling: the long one, and a short one if Python defines it.
    pub spellings: &'static [&'static str],
    /// True: takes a value; false: a switch.
    pub value: bool,
}

/// The shape of one command line.
pub struct Shape {
    pub words: &'static [&'static str],
    pub operands: usize,
    pub options: &'static [Opt],
}

/// A command line that matched a [`Shape`].
#[derive(Debug, PartialEq, Eq)]
pub struct Parsed {
    pub home: Option<String>,
    pub operands: Vec<String>,
    values: HashMap<&'static str, Vec<String>>,
    switches: Vec<&'static str>,
}

impl Parsed {
    /// The value of a value option, if it was given.
    pub fn value(&self, name: &str) -> Option<&str> {
        self.values
            .get(name)
            .and_then(|v| v.first())
            .map(String::as_str)
    }

    /// Every value an option was given, in order (one for an option that cannot repeat).
    pub fn values(&self, name: &str) -> &[String] {
        self.values.get(name).map_or(&[], Vec::as_slice)
    }

    pub fn switch(&self, name: &str) -> bool {
        self.switches.contains(&name)
    }
}

fn dashed(arg: &str) -> bool {
    arg.starts_with('-')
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
    let mut values: HashMap<&'static str, Vec<String>> = HashMap::new();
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
        let opt = shape.options.iter().find(|o| o.spellings.contains(&flag))?;
        let repeatable = opt.name.ends_with("[]");
        if (values.contains_key(opt.name) && !repeatable) || switches.contains(&opt.name) {
            return None;
        }
        if opt.value {
            let value = match inline {
                Some(v) => v.to_string(),
                None => it.next()?.clone(),
            };
            if dashed(&value) {
                return None;
            }
            values.entry(opt.name).or_default().push(value);
        } else {
            if inline.is_some() {
                return None;
            }
            switches.push(opt.name);
        }
    }
    if operands.len() != shape.operands {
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

    const LIST: Shape = Shape {
        words: &["work-order", "list"],
        operands: 0,
        options: &[
            Opt {
                name: "project",
                spellings: &["--project"],
                value: true,
            },
            Opt {
                name: "status",
                spellings: &["--status"],
                value: true,
            },
        ],
    };
    const TASKS: Shape = Shape {
        words: &["work-order", "tasks"],
        operands: 1,
        options: &[Opt {
            name: "verbose",
            spellings: &["--verbose", "-v"],
            value: false,
        }],
    };

    fn a(list: &[&str]) -> Vec<String> {
        list.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn the_exact_spellings_parse() {
        let p = parse(
            &a(&["--home", "H", "work-order", "list", "--status", "created"]),
            &LIST,
        )
        .unwrap();
        assert_eq!(p.home.as_deref(), Some("H"));
        assert_eq!(p.value("status"), Some("created"));
        assert_eq!(p.value("project"), None);
        let p = parse(
            &a(&["--home=H", "work-order", "list", "--project=P"]),
            &LIST,
        )
        .unwrap();
        assert_eq!(p.value("project"), Some("P"));
        // An empty value is a value (Python: falsy, so no filter, but it parses).
        let p = parse(&a(&["work-order", "list", "--status", ""]), &LIST).unwrap();
        assert_eq!(p.value("status"), Some(""));
        let p = parse(&a(&["work-order", "tasks", "-v", "abc"]), &TASKS).unwrap();
        assert!(p.switch("verbose"));
        assert_eq!(p.operands, vec!["abc"]);
        let p = parse(&a(&["work-order", "tasks", "abc", "--verbose"]), &TASKS).unwrap();
        assert!(p.switch("verbose"));
    }

    #[test]
    fn an_append_option_keeps_every_occurrence_and_no_other_may_repeat() {
        const CARRY: Shape = Shape {
            words: &["work-order", "carry-over"],
            operands: 1,
            options: &[
                Opt {
                    name: "task[]",
                    spellings: &["--task"],
                    value: true,
                },
                Opt {
                    name: "title",
                    spellings: &["--title"],
                    value: true,
                },
            ],
        };
        let p = parse(
            &a(&[
                "work-order",
                "carry-over",
                "w",
                "--task",
                "a",
                "--task=b",
                "--title",
                "T",
            ]),
            &CARRY,
        )
        .unwrap();
        assert_eq!(p.values("task[]"), ["a", "b"]);
        assert_eq!(p.value("task[]"), Some("a"));
        assert!(p.values("nope").is_empty());
        let twice = [
            "work-order",
            "carry-over",
            "w",
            "--title",
            "a",
            "--title",
            "b",
        ];
        assert!(parse(&a(&twice), &CARRY).is_none());
        // a dashed or dangling value is still refused
        assert!(parse(
            &a(&["work-order", "carry-over", "w", "--task", "-a"]),
            &CARRY
        )
        .is_none());
        assert!(parse(&a(&["work-order", "carry-over", "w", "--task"]), &CARRY).is_none());
    }

    #[test]
    fn everything_argparse_would_interpret_differently_is_refused() {
        for bad in [
            // abbreviation, an unknown flag, a repeated option, a dangling value
            &["work-order", "list", "--proj", "P"][..],
            &["work-order", "list", "--nope"],
            &["work-order", "list", "--status", "a", "--status", "b"],
            &["work-order", "list", "--status"],
            // a value that begins with a dash
            &["work-order", "list", "--status", "-x"],
            &["work-order", "list", "--status=-x"],
            // an operand where there is none, a missing or extra operand, a dashed operand
            &["work-order", "list", "extra"],
            &["work-order", "tasks"],
            &["work-order", "tasks", "a", "b"],
            &["work-order", "tasks", "--", "a"],
            &["work-order", "tasks", "-vv", "a"],
            &["work-order", "tasks", "--verbose=1", "a"],
            // --home after the command (Python: exit 2), repeated, dangling
            &["work-order", "list", "--home", "H"],
            &["--home", "A", "--home", "B", "work-order", "list"],
            &["--home"],
            // another global flag, a different command
            &["--debug", "work-order", "list"],
            &["--source-root", "S", "work-order", "list"],
            &["work-order", "show"],
            &["work-order"],
            &[],
        ] {
            let shape = if bad.contains(&"tasks") {
                &TASKS
            } else {
                &LIST
            };
            assert_eq!(parse(&a(bad), shape), None, "{bad:?}");
        }
    }
}
