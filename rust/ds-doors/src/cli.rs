//! The command line of the authority doors, as `ds` spells it: `client create --name X`,
//! `project register --path D`, `milestone close M --message W`, and what each prints.
//!
//! [`answer`] takes the words after the global `--home` (already resolved into the [`Env`]),
//! checks them against the exact grammar argparse would accept for that command, runs the door
//! and returns what Python's wrapper prints (`stdout`, `stderr`, exit code) or a [`Outcome::
//! Declined`] saying why Python must answer. A decline happens before anything is written.
//!
//! The grammar is deliberately narrower than argparse's. Python's parser takes abbreviated
//! flags (`--desc`), `--flag=value`, a flag more than once (the last wins), and prints a usage
//! error (exit 2) for what it cannot parse; this one takes the exact spellings once, with the
//! value as the next word or after `=`, and declines everything else, so every line it answers
//! is a line Python reads the same way. A value that starts with `-` is declined (argparse
//! would read it as a flag), and so is a number written any way but plain ASCII digits.

use std::collections::{HashMap, HashSet};

use serde_json::{json, Value};

use crate::common::ok;
use crate::{
    active_task, briefs, clients, milestones, profiles, projects, pyfmt, roots, DoorError, Env,
};

/// The schema version these doors were ported against: Python's `_connect` runs any pending
/// migration before it reads, and this port does not, so an older authority is Python's. A test
/// fails when a migration is added without this number moving.
pub const HEAD_SCHEMA: i64 = 164;

/// Every command line this module answers, as (group, command).
pub const COMMANDS: &[(&str, &str)] = &[
    ("client", "create"),
    ("client", "list"),
    ("client", "show"),
    ("client", "archive"),
    ("client", "delete"),
    ("client", "attach"),
    ("client", "detach"),
    ("profile", "create"),
    ("profile", "list"),
    ("profile", "switch"),
    ("profile", "show"),
    ("project", "register"),
    ("project", "onboard"),
    ("project", "list"),
    ("project", "status"),
    ("project", "set-active"),
    ("project", "deactivate"),
    ("project", "delete"),
    ("milestone", "create"),
    ("milestone", "list"),
    ("milestone", "close"),
    ("milestone", "delete"),
    ("design-brief", "show"),
    ("design-brief", "create"),
    ("design-brief", "lock"),
    ("design-brief", "update"),
    ("design-brief", "set-system"),
    ("task", "set-active"),
    ("task", "active"),
    ("task", "clear-active"),
];

/// The read verbs of [`COMMANDS`] that the router does not hand to this module: `ds-queries`
/// owns them (its grammar, its migration gate, `ds_route.QUERY_SHAPES`), and no verb may be on
/// two routes. They stay answerable through [`answer`] so the parity scenarios keep checking
/// both implementations against Python, and `project list --client|--by-client`, which the
/// query shape does not carry, is exercised here and answered by Python when routed.
pub const READS_ROUTED_ELSEWHERE: &[(&str, &str)] = &[
    ("client", "list"),
    ("client", "show"),
    ("profile", "list"),
    ("profile", "show"),
    ("project", "list"),
    ("project", "status"),
    ("milestone", "list"),
    ("design-brief", "show"),
];

/// The commands `ds-rs ds` claims for this module: [`COMMANDS`] without
/// [`READS_ROUTED_ELSEWHERE`].
pub fn routes() -> impl Iterator<Item = (&'static str, &'static str)> {
    COMMANDS
        .iter()
        .copied()
        .filter(|pair| !READS_ROUTED_ELSEWHERE.contains(pair))
}

/// What `ds` printed and returned.
#[derive(Debug, PartialEq, Eq)]
pub struct Answer {
    pub stdout: String,
    pub stderr: String,
    pub code: i32,
}

#[derive(Debug, PartialEq, Eq)]
pub enum Outcome {
    Answered(Answer),
    /// Python must answer; nothing was written. The text says why.
    Declined(String),
}

fn decline(why: impl Into<String>) -> Outcome {
    Outcome::Declined(why.into())
}

/// The grammar of one command.
struct Spec {
    positionals: usize,
    /// Flags that take a value.
    values: &'static [&'static str],
    /// Flags that stand alone.
    switches: &'static [&'static str],
    /// Flags (of `values`) argparse requires.
    required: &'static [&'static str],
}

#[derive(Default)]
struct Parsed {
    pos: Vec<String>,
    val: HashMap<&'static str, String>,
    sw: HashSet<&'static str>,
}

impl Parsed {
    fn v(&self, flag: &str) -> Option<&str> {
        self.val.get(flag).map(String::as_str)
    }
    fn pos(&self, i: usize) -> &str {
        &self.pos[i]
    }
    fn on(&self, flag: &str) -> bool {
        self.sw.contains(flag)
    }
}

fn parse(spec: &Spec, rest: &[String]) -> Option<Parsed> {
    let mut out = Parsed::default();
    let mut it = rest.iter();
    while let Some(arg) = it.next() {
        if let Some(flag_text) = arg.strip_prefix("--") {
            let (name, inline) = match flag_text.split_once('=') {
                Some((n, v)) => (n, Some(v.to_string())),
                None => (flag_text, None),
            };
            let name = format!("--{name}");
            if let Some(flag) = spec.values.iter().find(|f| **f == name) {
                if out.val.contains_key(flag) {
                    return None;
                }
                let value = match inline {
                    Some(v) => v,
                    None => it.next()?.clone(),
                };
                if value.starts_with('-') {
                    return None;
                }
                out.val.insert(flag, value);
            } else {
                let flag = spec.switches.iter().find(|f| **f == name)?;
                if inline.is_some() || !out.sw.insert(flag) {
                    return None;
                }
            }
        } else if arg.starts_with('-') {
            return None;
        } else {
            out.pos.push(arg.clone());
        }
    }
    if out.pos.len() != spec.positionals || spec.required.iter().any(|r| !out.val.contains_key(r)) {
        return None;
    }
    Some(out)
}

/// `int(text)` for plain digits only.
fn plain_int(text: &str) -> Option<i64> {
    if text.is_empty() || !text.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    text.parse().ok()
}

/// `print(json.dumps(doc, indent=2))`.
fn indent2(doc: &Value) -> String {
    format!("{}\n", pyfmt::dumps_indent2(doc))
}

/// `print(json.dumps(doc))`.
fn compact(doc: &Value) -> String {
    format!("{}\n", pyfmt::dumps_compact(doc))
}

fn code(doc: &Value) -> i32 {
    if ok(doc) {
        0
    } else {
        1
    }
}

fn done(stdout: String, code: i32) -> Outcome {
    Outcome::Answered(Answer {
        stdout,
        stderr: String::new(),
        code,
    })
}

/// `_print` of `ds client` and the `print(json.dumps(result, indent=2)); return 0 if ok else 1`
/// of the other groups.
fn print_indent2(doc: Value) -> Outcome {
    done(indent2(&doc), code(&doc))
}

/// Is the authority at the schema these doors were ported against?
fn authority_is_head(env: &Env) -> bool {
    let Ok(conn) = rusqlite::Connection::open_with_flags(
        &env.db,
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY | rusqlite::OpenFlags::SQLITE_OPEN_URI,
    ) else {
        return false;
    };
    ds_store::applied_schema_version(&conn) == HEAD_SCHEMA
}

/// Run one command line: `args` are the words after the global flags.
pub fn answer(env: &Env, args: &[String]) -> Outcome {
    let (Some(group), Some(command)) = (args.first(), args.get(1)) else {
        return decline("not a command with a group and a command");
    };
    if !COMMANDS.iter().any(|(g, c)| g == group && c == command) {
        return decline(format!("`{group} {command}` is not ported"));
    }
    if !authority_is_head(env) {
        return decline(format!(
            "the authority is not at schema {HEAD_SCHEMA}; Python's connection migrates it first"
        ));
    }
    match run(env, group, command, &args[2..]) {
        Ok(outcome) => outcome,
        Err(DoorError::Refused(why)) => decline(why),
        // Python raises here: a traceback on stderr, nothing on stdout, exit 1.
        Err(other) => Outcome::Answered(Answer {
            stdout: String::new(),
            stderr: format!("{other}\n"),
            code: 1,
        }),
    }
}

fn run(env: &Env, group: &str, command: &str, rest: &[String]) -> crate::Result<Outcome> {
    macro_rules! parsed {
        ($spec:expr) => {
            match parse(&$spec, rest) {
                Some(p) => p,
                None => {
                    return Ok(decline(
                        "the line is not one this port reads exactly as Python does",
                    ))
                }
            }
        };
    }
    const NONE: &[&str] = &[];
    let plain = |positionals| Spec {
        positionals,
        values: NONE,
        switches: NONE,
        required: NONE,
    };
    Ok(match (group, command) {
        ("client", "create") => {
            let p = parsed!(Spec {
                positionals: 0,
                values: &["--name", "--description"],
                switches: NONE,
                required: &["--name"],
            });
            let name = p.v("--name").unwrap_or("");
            print_indent2(clients::create_client(
                env,
                name,
                p.v("--description").unwrap_or(""),
            )?)
        }
        ("client", "list") => {
            let p = parsed!(Spec {
                positionals: 0,
                values: NONE,
                switches: &["--include-archived"],
                required: NONE,
            });
            print_indent2(clients::list_command(env, p.on("--include-archived"))?)
        }
        ("client", "show") => {
            let p = parsed!(plain(1));
            print_indent2(clients::show_command(env, p.pos(0))?)
        }
        ("client", "archive") => {
            let p = parsed!(plain(1));
            print_indent2(clients::archive_client(env, p.pos(0))?)
        }
        ("client", "delete") => {
            let p = parsed!(plain(1));
            print_indent2(clients::delete_client(env, p.pos(0))?)
        }
        ("client", "attach") => {
            let p = parsed!(Spec {
                positionals: 1,
                values: &["--client"],
                switches: NONE,
                required: &["--client"],
            });
            print_indent2(clients::assign_project_client(
                env,
                p.pos(0),
                p.v("--client").unwrap_or(""),
            )?)
        }
        ("client", "detach") => {
            let p = parsed!(plain(1));
            print_indent2(clients::detach_project_client(env, p.pos(0))?)
        }
        ("profile", "create") => {
            let p = parsed!(Spec {
                positionals: 0,
                values: &[
                    "--name",
                    "--client",
                    "--claude-config-dir",
                    "--mcp-client-name"
                ],
                switches: NONE,
                required: &["--name", "--client"],
            });
            print_indent2(profiles::create_profile(
                env,
                p.v("--name").unwrap_or(""),
                p.v("--client").unwrap_or(""),
                p.v("--claude-config-dir"),
                p.v("--mcp-client-name"),
            )?)
        }
        ("profile", "list") => {
            parsed!(plain(0));
            print_indent2(profiles::list_command(env)?)
        }
        ("profile", "switch") => {
            let p = parsed!(plain(1));
            print_indent2(profiles::switch_active_profile(env, p.pos(0))?)
        }
        ("profile", "show") => {
            parsed!(plain(0));
            print_indent2(profiles::show_command(env)?)
        }
        ("project", "register") => {
            let p = parsed!(Spec {
                positionals: 0,
                values: &["--name", "--description", "--path", "--client"],
                switches: NONE,
                required: &["--name", "--path"],
            });
            let Some(path) = existing_dir(env, p.v("--path").unwrap_or("")) else {
                return Ok(decline("the project path is not an existing directory"));
            };
            let mut doc = projects::register_project(
                env,
                p.v("--name").unwrap_or(""),
                p.v("--description").unwrap_or(""),
                &path,
                p.v("--client"),
            )?;
            if ok(&doc) {
                let hint = projects::set_active_hint(doc["project_id"].as_str().unwrap_or(""));
                if let Value::Object(m) = &mut doc {
                    m.insert("hint".into(), json!(hint));
                }
            }
            print_indent2(doc)
        }
        ("project", "onboard") => {
            let p = parsed!(Spec {
                positionals: 1,
                values: &["--name", "--description", "--client"],
                switches: &["--plan"],
                required: &["--description"],
            });
            return project_onboard(env, &p);
        }
        ("project", "list") => {
            let p = parsed!(Spec {
                positionals: 0,
                values: &["--status", "--client"],
                switches: &["--include-deleted", "--by-client"],
                required: NONE,
            });
            let client = p.v("--client").filter(|c| !c.is_empty());
            if p.on("--by-client") {
                print_indent2(projects::list_by_client(env)?)
            } else if let Some(client) = client {
                print_indent2(projects::list_for_client(env, client)?)
            } else {
                print_indent2(projects::list_projects(
                    env,
                    p.v("--status").unwrap_or("active"),
                    p.on("--include-deleted"),
                )?)
            }
        }
        ("project", "status") => {
            let p = parsed!(plain(1));
            print_indent2(projects::project_status(env, p.pos(0))?)
        }
        ("project", "set-active") => {
            let p = parsed!(plain(1));
            print_indent2(projects::set_active_project(env, p.pos(0))?)
        }
        ("project", "deactivate") => {
            let p = parsed!(plain(1));
            print_indent2(projects::deactivate_project(env, p.pos(0))?)
        }
        ("project", "delete") => {
            let p = parsed!(Spec {
                positionals: 1,
                values: NONE,
                switches: &["--confirm"],
                required: NONE,
            });
            let mut doc = projects::delete_project(env, p.pos(0), p.on("--confirm"))?;
            if !ok(&doc) {
                // The wrapper words the refusal with the flag, not the keyword argument.
                if let Some(error) = doc["error"].as_str() {
                    if error.contains("Pass confirm=True") {
                        let fixed = error.replace("Pass confirm=True", "Pass --confirm");
                        doc["error"] = json!(fixed);
                    }
                }
            }
            done(compact(&doc), code(&doc))
        }
        ("milestone", "create") => {
            let p = parsed!(Spec {
                positionals: 1,
                values: &["--title", "--description", "--order"],
                switches: NONE,
                required: &["--title", "--description"],
            });
            let order = match p.v("--order") {
                Some(text) => match plain_int(text) {
                    Some(n) => n,
                    None => return Ok(decline("--order is not plain digits")),
                },
                None => 0,
            };
            let doc = milestones::create_milestone(
                env,
                p.pos(0),
                p.v("--title").unwrap_or(""),
                p.v("--description").unwrap_or(""),
                order,
            )?;
            let mut out = indent2(&doc);
            if !ok(&doc) {
                return Ok(done(out, 1));
            }
            let id = doc["milestone_id"].as_str().unwrap_or("");
            out.push_str(&format!("{}\n", milestones::create_hint(p.pos(0), id)));
            done(out, 0)
        }
        ("milestone", "list") => {
            let p = parsed!(plain(1));
            print_indent2(milestones::list_milestones(env, p.pos(0))?)
        }
        ("milestone", "close") => {
            let p = parsed!(Spec {
                positionals: 1,
                values: &["--message"],
                switches: &["--force"],
                required: NONE,
            });
            let Some(message) = p.v("--message") else {
                return Ok(decline(
                    "closing a milestone through its gates reads the .planning artifacts",
                ));
            };
            if p.on("--force") {
                let doc = json!({"ok": false, "error": "An operator message does not combine with --force."});
                return Ok(done(compact(&doc), 1));
            }
            let doc = milestones::close_on_operator_message(env, p.pos(0), message)?;
            done(compact(&doc), code(&doc))
        }
        ("milestone", "delete") => {
            let p = parsed!(Spec {
                positionals: 1,
                values: &["--reason"],
                switches: NONE,
                required: &["--reason"],
            });
            let doc = milestones::delete_milestone(env, p.pos(0), p.v("--reason").unwrap_or(""))?;
            done(compact(&doc), code(&doc))
        }
        ("design-brief", "show") => {
            let p = parsed!(plain(1));
            let doc = briefs::get_design_brief(env, p.pos(0))?;
            if ok(&doc) && doc.get("brief_id").is_none() {
                let message = doc["message"].as_str().unwrap_or("No design brief found.");
                return Ok(done(format!("{message}\n"), 0));
            }
            print_indent2(doc)
        }
        ("design-brief", "create") => {
            let p = parsed!(plain(1));
            let doc = briefs::create_design_brief(env, p.pos(0))?;
            if !ok(&doc) {
                return Ok(done(compact(&doc), 1));
            }
            let id = doc["brief_id"].as_str().unwrap_or("");
            let first = if doc["created"] == json!(false) {
                format!("Draft brief already exists: {id}")
            } else {
                format!("Draft brief created: {id}")
            };
            done(
                format!(
                    "{first}\nNext: {}\n",
                    doc["next_step"].as_str().unwrap_or("")
                ),
                0,
            )
        }
        ("design-brief", "lock") => {
            let p = parsed!(plain(1));
            let doc = briefs::lock_design_brief(env, p.pos(0))?;
            if !ok(&doc) {
                return Ok(done(compact(&doc), 1));
            }
            let text = match doc.get("message").and_then(Value::as_str) {
                Some(m) if !m.is_empty() => m.to_string(),
                _ => format!("Brief {} locked.", p.pos(0)),
            };
            done(format!("{text}\n"), 0)
        }
        ("design-brief", "update") => {
            let p = parsed!(Spec {
                positionals: 1,
                values: &["--field", "--value"],
                switches: NONE,
                required: &["--field", "--value"],
            });
            print_indent2(briefs::update_design_brief_field(
                env,
                p.pos(0),
                p.v("--field").unwrap_or(""),
                p.v("--value").unwrap_or(""),
            )?)
        }
        ("design-brief", "set-system") => {
            let p = parsed!(plain(2));
            print_indent2(briefs::set_design_system(env, p.pos(0), p.pos(1))?)
        }
        ("task", sub @ ("set-active" | "active" | "clear-active")) => {
            if std::env::var_os("DS_ACTIVE_TASK_PATH").is_some_and(|v| !v.is_empty()) {
                return Ok(decline(
                    "DS_ACTIVE_TASK_PATH names a file; the active task is kept there, not in the authority",
                ));
            }
            match sub {
                "set-active" => {
                    let p = parsed!(plain(1));
                    let set = active_task::set_active_task(env, p.pos(0))?;
                    if set.ok {
                        done(indent2(&set.doc), 0)
                    } else {
                        Outcome::Answered(Answer {
                            stdout: String::new(),
                            stderr: indent2(&set.doc),
                            code: 1,
                        })
                    }
                }
                "active" => {
                    parsed!(plain(0));
                    done(indent2(&active_task::active_task(env)?), 0)
                }
                _ => {
                    parsed!(plain(0));
                    done(indent2(&active_task::clear_active_task(env)?), 0)
                }
            }
        }
        _ => decline(format!("`{group} {command}` is not ported")),
    })
}

/// `Path(text).resolve()` for a path that exists and is a directory.
fn existing_dir(env: &Env, text: &str) -> Option<std::path::PathBuf> {
    if text.is_empty() || text.starts_with('~') {
        return None;
    }
    let base = env.cwd.clone().or_else(|| std::env::current_dir().ok())?;
    let path = base.join(text);
    path.is_dir().then(|| roots::resolve_path(&path))
}

/// `_project_onboard`.
fn project_onboard(env: &Env, p: &Parsed) -> crate::Result<Outcome> {
    let text = p.pos(0);
    if text.is_empty() || text.starts_with('~') {
        return Ok(decline("onboard resolves ~ and the empty path itself"));
    }
    let base = env
        .cwd
        .clone()
        .or_else(|| std::env::current_dir().ok())
        .unwrap_or_default();
    let joined = base.join(text);
    if !joined.exists() {
        return Ok(decline(
            "the path does not exist, so Python's resolve() decides its spelling",
        ));
    }
    let target = roots::resolve_path(&joined);
    let shown = roots::py_path_str(&target);
    if !target.is_dir() {
        let doc = json!({
            "ok": false,
            "error": format!("Not a directory: {shown}"),
            "remedy": "onboard an existing checkout",
        });
        return Ok(done(indent2(&doc), 1));
    }
    let own_name = target
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_default();
    let name = p.v("--name").filter(|n| !n.is_empty()).unwrap_or(&own_name);
    let description = p.v("--description").unwrap_or("");
    if p.on("--plan") {
        let doc = json!({
            "ok": true,
            "mode": "plan",
            "project_path": shown,
            "would_register": {"name": name, "description": description},
        });
        return Ok(done(indent2(&doc), 0));
    }
    let registered = projects::register_project(env, name, description, &target, p.v("--client"))?;
    if !ok(&registered) {
        let mut doc = serde_json::Map::new();
        doc.insert("ok".into(), json!(false));
        doc.insert("stage".into(), json!("register"));
        if let Value::Object(m) = registered {
            for (k, v) in m {
                doc.insert(k, v);
            }
        }
        return Ok(done(indent2(&Value::Object(doc)), 1));
    }
    let id = registered["project_id"].as_str().unwrap_or("").to_string();
    let doc = json!({
        "ok": true,
        "project_id": id,
        "name": registered["name"],
        "project_path": shown,
        "marker_written": registered.get("marker_written").cloned().unwrap_or(Value::Null),
        "hint": format!("To make this the active project, run: ds project set-active {id}"),
    });
    Ok(done(indent2(&doc), 0))
}
